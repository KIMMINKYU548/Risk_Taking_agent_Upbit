from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


@dataclass
class EntryEvent:
    ts: float
    market: str
    trigger: str
    source: str


@dataclass
class ExitEvent:
    ts: float
    market: str
    reason: str
    pnl_pct: float | None


def _read_jsonl(path: Path) -> Iterable[dict]:
    if not path.exists():
        return []
    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _entry_from_reason(reason: str | None) -> str:
    if not reason:
        return "unknown"
    if reason.startswith("order_sent:"):
        tag = reason.split(":", 1)[1].strip()
        return tag or "unknown"
    if reason == "order_sent":
        return "breakout_legacy"
    return "unknown"


def load_entries(decisions_path: Path, trades_path: Path) -> list[EntryEvent]:
    entries: list[EntryEvent] = []
    for row in _read_jsonl(decisions_path):
        if row.get("status") != "success":
            continue
        market = row.get("market")
        ts = row.get("ts")
        if not market or ts is None:
            continue
        trigger = _entry_from_reason(row.get("reason"))
        entries.append(EntryEvent(ts=float(ts), market=market, trigger=trigger, source="decisions"))

    # Optional fallback: trades.jsonl may contain entry_trigger for old/future formats.
    for row in _read_jsonl(trades_path):
        market = row.get("market")
        ts = row.get("ts")
        trigger = row.get("entry_trigger")
        if not market or ts is None or not trigger:
            continue
        entries.append(
            EntryEvent(ts=float(ts), market=market, trigger=str(trigger), source="trades_fallback")
        )

    # Deduplicate by (market, ts rounded to 3 decimals, trigger) to avoid double-counting.
    uniq: dict[tuple[str, float, str], EntryEvent] = {}
    for e in entries:
        key = (e.market, round(e.ts, 3), e.trigger)
        if key not in uniq:
            uniq[key] = e
    return sorted(uniq.values(), key=lambda x: x.ts)


def load_exits(monitor_path: Path) -> list[ExitEvent]:
    exits: list[ExitEvent] = []
    for row in _read_jsonl(monitor_path):
        if row.get("status") != "sell_sent":
            continue
        market = row.get("market")
        ts = row.get("ts")
        if not market or ts is None:
            continue
        pnl_raw = row.get("pnl_pct")
        pnl = float(pnl_raw) if pnl_raw is not None else None
        exits.append(
            ExitEvent(
                ts=float(ts),
                market=market,
                reason=str(row.get("reason", "unknown")),
                pnl_pct=pnl,
            )
        )
    return sorted(exits, key=lambda x: x.ts)


def match_trades(entries: list[EntryEvent], exits: list[ExitEvent]) -> list[tuple[EntryEvent, ExitEvent]]:
    # Match each entry to the earliest later exit for the same market (consume-once).
    matches: list[tuple[EntryEvent, ExitEvent]] = []
    used_exit_idx: set[int] = set()
    for entry in entries:
        for i, ex in enumerate(exits):
            if i in used_exit_idx:
                continue
            if ex.market != entry.market:
                continue
            if ex.ts < entry.ts:
                continue
            used_exit_idx.add(i)
            matches.append((entry, ex))
            break
    return matches


def summarize(matches: list[tuple[EntryEvent, ExitEvent]]) -> dict[str, dict]:
    by_trigger: dict[str, list[float]] = {}
    by_reason: dict[str, int] = {}
    for entry, ex in matches:
        if ex.pnl_pct is None:
            continue
        by_trigger.setdefault(entry.trigger, []).append(ex.pnl_pct)
        key = f"{entry.trigger}:{ex.reason}"
        by_reason[key] = by_reason.get(key, 0) + 1

    summary: dict[str, dict] = {}
    for trigger, pnls in by_trigger.items():
        wins = [v for v in pnls if v > 0]
        losses = [v for v in pnls if v <= 0]
        summary[trigger] = {
            "trades": len(pnls),
            "win_rate_pct": (len(wins) / len(pnls) * 100.0) if pnls else 0.0,
            "avg_pnl_pct": (sum(pnls) / len(pnls) * 100.0) if pnls else 0.0,
            "avg_win_pct": (sum(wins) / len(wins) * 100.0) if wins else 0.0,
            "avg_loss_pct": (sum(losses) / len(losses) * 100.0) if losses else 0.0,
        }
    summary["_reason_counts"] = by_reason
    return summary


def _filter_by_since_hours(
    entries: list[EntryEvent], exits: list[ExitEvent], since_hours: float | None
) -> tuple[list[EntryEvent], list[ExitEvent]]:
    if since_hours is None or since_hours <= 0:
        return entries, exits
    cutoff = time.time() - (since_hours * 3600.0)
    return (
        [e for e in entries if e.ts >= cutoff],
        [x for x in exits if x.ts >= cutoff],
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare performance between breakout and pullback entry triggers."
    )
    parser.add_argument(
        "--decisions",
        type=Path,
        default=Path("upbit_agent_v6/logs/decisions.jsonl"),
        help="Path to decisions.jsonl",
    )
    parser.add_argument(
        "--trades",
        type=Path,
        default=Path("upbit_agent_v6/logs/trades.jsonl"),
        help="Path to trades.jsonl",
    )
    parser.add_argument(
        "--monitor-events",
        type=Path,
        default=Path("Monitoring_agent/logs/monitor_events.jsonl"),
        help="Path to monitor_events.jsonl",
    )
    parser.add_argument(
        "--since-hours",
        type=float,
        default=None,
        help="Analyze only data within recent N hours",
    )
    args = parser.parse_args()

    entries = load_entries(args.decisions, args.trades)
    exits = load_exits(args.monitor_events)
    entries, exits = _filter_by_since_hours(entries, exits, args.since_hours)
    matches = match_trades(entries, exits)
    summary = summarize(matches)

    print("=== Entry Trigger Performance Report ===")
    print(
        "entries={} exits={} matched={} since_hours={}".format(
            len(entries),
            len(exits),
            len(matches),
            args.since_hours if args.since_hours is not None else "all",
        )
    )

    trigger_keys = sorted([k for k in summary.keys() if not k.startswith("_")])
    if not trigger_keys:
        print("No matched trades with pnl data yet.")
        return
    for key in trigger_keys:
        row = summary[key]
        print(
            (
                f"[{key}] trades={row['trades']} "
                f"win_rate={row['win_rate_pct']:.1f}% "
                f"avg_pnl={row['avg_pnl_pct']:.3f}% "
                f"avg_win={row['avg_win_pct']:.3f}% "
                f"avg_loss={row['avg_loss_pct']:.3f}%"
            )
        )

    reason_counts = summary.get("_reason_counts", {})
    if reason_counts:
        print("--- exit reason counts by trigger ---")
        for key, cnt in sorted(reason_counts.items(), key=lambda x: x[1], reverse=True):
            print(f"{key}: {cnt}")


if __name__ == "__main__":
    main()

