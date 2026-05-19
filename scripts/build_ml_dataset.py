from __future__ import annotations

import argparse
import bisect
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from upbit_agent_v6.ml.scenario import compute_entry_scenario


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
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


def read_all_monitor_rows(base_path: Path) -> list[dict[str, Any]]:
    """monitor_events*.jsonl 파일을 모두 읽어 통합 반환.

    CT daemon은 default --monitor 경로(monitor_events.jsonl)만 전달하지만,
    실제 sell_sent 이벤트는 monitor_events 1115.jsonl 등 번호 붙은 파일에 분산되어 있다.
    """
    rows: list[dict[str, Any]] = []
    parent = base_path.parent
    for fpath in sorted(parent.glob("monitor_events*.jsonl")):
        rows.extend(read_jsonl(fpath))
    return rows


def _collect_errors_exits(errors_path: Path) -> list[dict[str, Any]]:
    """errors.jsonl의 position_reconciled_closed + loss_cooldown_armed 조합으로
    sell_sent 형식의 exit 이벤트 목록을 생성한다.

    monitor_events에서 sell_sent가 없는 거래(reconciled 청산)의 fallback으로 사용.
    pnl_pct는 loss_cooldown_armed 이벤트에서, KRW 금액은 allocation_refreshed로 추정.
    """
    if not errors_path.exists():
        return []

    reconciled: list[dict[str, Any]] = []
    cooldown_events: list[dict[str, Any]] = []
    allocation_events: list[dict[str, Any]] = []

    for row in read_jsonl(errors_path):
        ctx = row.get("context", "")
        ts = to_float(row.get("ts")) or 0.0
        market = str(row.get("market", ""))
        if ctx == "position_reconciled_closed" and market:
            reconciled.append({"market": market, "ts": ts})
        elif ctx == "loss_cooldown_armed" and market:
            cooldown_events.append({
                "market": market,
                "ts": ts,
                "pnl_pct": to_float(row.get("pnl_pct")),
            })
        elif ctx == "allocation_refreshed":
            alloc = to_float(row.get("allocation_krw"))
            if alloc is not None and alloc > 0:
                allocation_events.append({"ts": ts, "allocation_krw": alloc})

    allocation_events.sort(key=lambda x: x["ts"])

    def _nearest_alloc(target_ts: float) -> float:
        """target_ts 이전 가장 최근 진입 규모 allocation_krw 반환.

        allocation_refreshed는 진입 직전(~30,000 KRW)과 진입 후 잔액(~430 KRW) 두 레벨로 나뉜다.
        청산 시점 이전의 이벤트 중 10,000 KRW 이상인 가장 최근 값을 사용한다.
        (= 해당 포지션 진입 당시의 배정 금액에 해당)
        """
        best = 30000.0  # default: 3만원 기준
        for a in allocation_events:
            if a["ts"] <= target_ts and a["allocation_krw"] > 10000.0:
                best = a["allocation_krw"]
        return best

    used: set[int] = set()
    exits: list[dict[str, Any]] = []
    for rec in reconciled:
        best_match: tuple[int, dict[str, Any]] | None = None
        for i, c in enumerate(cooldown_events):
            if i in used:
                continue
            if c["market"] == rec["market"] and abs(c["ts"] - rec["ts"]) <= 30:
                if best_match is None or abs(c["ts"] - rec["ts"]) < abs(best_match[1]["ts"] - rec["ts"]):
                    best_match = (i, c)
        if best_match is None:
            continue
        used.add(best_match[0])
        pnl = best_match[1]["pnl_pct"]
        if pnl is None:
            continue
        alloc_krw = _nearest_alloc(rec["ts"])
        fee_rate = 0.001  # Upbit 매수+매도 합산 수수료 0.1%
        net_krw = pnl * alloc_krw - fee_rate * alloc_krw
        exits.append({
            "ts": rec["ts"],
            "market": rec["market"],
            "status": "sell_sent",  # build_dataset 필터 통과용
            "reason": "reconciled",
            "pnl_pct": pnl,
            "net_pnl_krw_est": net_krw,
        })
    return exits


def to_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _nearest_before(
    rows: list[dict[str, Any]],
    ts_key: str,
    target_ts: float,
    max_age_sec: float,
) -> dict[str, Any] | None:
    if not rows:
        return None
    times = [to_float(r.get(ts_key)) or 0.0 for r in rows]
    idx = bisect.bisect_right(times, target_ts) - 1
    if idx < 0:
        return None
    row = rows[idx]
    ts = to_float(row.get(ts_key))
    if ts is None or target_ts - ts > max_age_sec:
        return None
    return row


def build_dataset(
    trades_rows: list[dict[str, Any]],
    monitor_rows: list[dict[str, Any]],
    decisions_rows: list[dict[str, Any]],
    spikes_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    entries = []
    for row in trades_rows:
        ts = to_float(row.get("ts"))
        market = row.get("market")
        if ts is None or not market:
            continue
        entries.append(
            {
                "entry_ts": ts,
                "market": str(market),
                "entry_trigger": str(row.get("entry_trigger", "unknown")),
                "rvi": to_float(row.get("rvi")),
                "pa": to_float(row.get("pa")),
                "obp": to_float(row.get("obp")),
                "best_share": to_float(row.get("best_share")),
                "spread_pct": to_float(row.get("spread_pct")),
                "pullback_ratio": to_float(row.get("pullback_ratio")),
                "scenario_id": str(row.get("scenario_id", "")),
                "zone": str(row.get("zone", "NONE")),
                "intra_rvi": to_float(row.get("intra_rvi")),
                "intra_rvi_projected": to_float(row.get("intra_rvi_projected")),
                "rvi_ladder_stage": to_float(row.get("rvi_ladder_stage")),
                "rvi_ladder_prev_mult": to_float(row.get("rvi_ladder_prev_mult")),
                "rvi_ladder_required_mult": to_float(row.get("rvi_ladder_required_mult")),
                "rvi_ladder_pass": to_float(row.get("rvi_ladder_pass")),
                "rvi_ladder_triggered": to_float(row.get("rvi_ladder_triggered")),
                # ── 시장 국면 피처 ─────────────────────────────────────
                "btc_pct_1h": to_float(row.get("btc_pct_1h")),
                "market_up_ratio": to_float(row.get("market_up_ratio")),
                # ── SC14 Pre-Spike 특화 피처 ───────────────────────────
                "cvd_slope_30s": to_float(row.get("cvd_slope_30s")),
                "cvd_10s": to_float(row.get("cvd_10s")),
                "cvd_30s": to_float(row.get("cvd_30s")),
                "vol_accel_30s": to_float(row.get("vol_accel_30s")),
                "rvi_tick_trend": to_float(row.get("rvi_tick_trend")),
            }
        )

    entries.sort(key=lambda x: (x["market"], x["entry_ts"]))
    exits_by_market: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in monitor_rows:
        if row.get("status") != "sell_sent":
            continue
        ts = to_float(row.get("ts"))
        market = row.get("market")
        if ts is None or not market:
            continue
        exits_by_market[str(market)].append(row)
    for market in exits_by_market:
        exits_by_market[market].sort(key=lambda x: float(x.get("ts", 0)))

    by_market: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        by_market[e["market"]].append(e)
    decisions_by_market: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in decisions_rows:
        market = row.get("market")
        ts = to_float(row.get("ts"))
        if not market or ts is None:
            continue
        decisions_by_market[str(market)].append(row)
    for market in decisions_by_market:
        decisions_by_market[market].sort(key=lambda x: float(x.get("ts", 0)))
    spikes_by_market: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in spikes_rows:
        market = row.get("market")
        ts = to_float(row.get("ts"))
        if not market or ts is None:
            continue
        spikes_by_market[str(market)].append(row)
    for market in spikes_by_market:
        spikes_by_market[market].sort(key=lambda x: float(x.get("ts", 0)))

    out_rows: list[dict[str, Any]] = []
    last_entry_ts_by_market: dict[str, float] = {}
    for market, market_entries in by_market.items():
        exits = exits_by_market.get(market, [])
        m_decisions = decisions_by_market.get(market, [])
        m_spikes = spikes_by_market.get(market, [])
        for i, e in enumerate(market_entries):
            start_ts = e["entry_ts"]
            prev_entry_ts = last_entry_ts_by_market.get(market)
            last_entry_ts_by_market[market] = start_ts
            end_ts = (
                market_entries[i + 1]["entry_ts"] if i + 1 < len(market_entries) else float("inf")
            )
            matched = [
                x
                for x in exits
                if start_ts <= float(x.get("ts", 0)) < end_ts
            ]
            net_krw_list = [to_float(x.get("net_pnl_krw_est")) for x in matched]
            pnl_pct_list = [to_float(x.get("pnl_pct")) for x in matched]
            reasons = [str(x.get("reason", "unknown")) for x in matched]
            net_krw_valid = [x for x in net_krw_list if x is not None]
            pnl_pct_valid = [x for x in pnl_pct_list if x is not None]
            label_sum_exit_pnl_pct = sum(pnl_pct_valid) if pnl_pct_valid else None

            label_net_krw = sum(net_krw_valid) if net_krw_valid else None
            first_exit_pnl = pnl_pct_valid[0] if pnl_pct_valid else None
            if label_net_krw is not None:
                label_win = 1 if label_net_krw > 0 else 0
            elif first_exit_pnl is not None:
                label_win = 1 if first_exit_pnl > 0 else 0
            else:
                label_win = None

            near_confirm = _nearest_before(
                [
                    r
                    for r in m_decisions
                    if r.get("status") == "skip"
                    and r.get("reason") == "spike_wait_confirmation"
                ],
                ts_key="ts",
                target_ts=start_ts,
                max_age_sec=90.0,
            )
            near_spike = _nearest_before(
                m_spikes,
                ts_key="ts",
                target_ts=start_ts,
                max_age_sec=45.0,
            )
            pre_120 = [r for r in m_decisions if start_ts - 120.0 <= float(r.get("ts", 0)) < start_ts]
            pre_skip_120 = [r for r in pre_120 if r.get("status") == "skip"]
            pre_skip_reason = defaultdict(int)
            for r in pre_skip_120:
                pre_skip_reason[str(r.get("reason", "unknown"))] += 1
            near_spike_age_sec = (
                max(0.0, start_ts - float(near_spike.get("ts", 0))) if near_spike else None
            )

            out_rows.append(
                {
                    **e,
                    "scenario_id": (
                        e.get("scenario_id")
                        or compute_entry_scenario(
                            spread_pct=e.get("spread_pct"),
                            pct_change_60s=(
                                to_float(near_spike.get("pct_change_60s")) if near_spike else None
                            ),
                            rvi=e.get("rvi"),
                            trade_imbalance=(
                                to_float(near_spike.get("trade_imbalance")) if near_spike else None
                            ),
                            input_state=(
                                str(near_spike.get("input_state", "unknown"))
                                if near_spike
                                else "unknown"
                            ),
                            pullback_ratio=e.get("pullback_ratio"),
                        )
                    ),
                    "minutes_since_last_entry_market": (
                        None
                        if prev_entry_ts is None
                        else max(0.0, (start_ts - prev_entry_ts) / 60.0)
                    ),
                    "entry_hour_kst": int((start_ts // 3600) % 24),
                    "exit_event_count": len(matched),
                    "exit_reasons": ",".join(reasons[:6]),
                    "label_net_pnl_krw": label_net_krw,
                    "label_first_exit_pnl_pct": first_exit_pnl,
                    "label_sum_exit_pnl_pct": label_sum_exit_pnl_pct,
                    "label_win": label_win,
                    "label_has_net_krw": 1 if label_net_krw is not None else 0,
                    "chase_pct": to_float(near_confirm.get("chase_pct")) if near_confirm else None,
                    "confirm_rvi_required": (
                        to_float(near_confirm.get("confirm_rvi_required")) if near_confirm else None
                    ),
                    "confirm_cond_breakout": (
                        1 if near_confirm and near_confirm.get("cond_breakout") is True else 0
                    ),
                    "confirm_cond_rvi": (
                        1 if near_confirm and near_confirm.get("cond_rvi") is True else 0
                    ),
                    "confirm_cond_obp": (
                        1 if near_confirm and near_confirm.get("cond_obp") is True else 0
                    ),
                    "confirm_cond_pct": (
                        1 if near_confirm and near_confirm.get("cond_pct") is True else 0
                    ),
                    "pct_change_60s": (
                        to_float(near_spike.get("pct_change_60s")) if near_spike else None
                    ),
                    "trade_imbalance": (
                        to_float(near_spike.get("trade_imbalance")) if near_spike else None
                    ),
                    "trade_imbalance_raw": (
                        to_float(near_spike.get("trade_imbalance_raw")) if near_spike else None
                    ),
                    "input_state": str(near_spike.get("input_state", "unknown")) if near_spike else "unknown",
                    "near_spike_age_sec": near_spike_age_sec,
                    "pre_skip_120s": len(pre_skip_120),
                    "pre_skip_rvi_low_120s": pre_skip_reason.get("rvi_low", 0),
                    "pre_skip_spread_high_120s": pre_skip_reason.get("spread_high", 0),
                    "pre_skip_trade_imbalance_low_120s": pre_skip_reason.get("trade_imbalance_low", 0),
                    "pre_skip_pullback_imbalance_low_120s": pre_skip_reason.get(
                        "pullback_imbalance_low", 0
                    ),
                }
            )

    return out_rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Build ML mart from trading logs")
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
        default=Path("upbit_agent_v6/logs/ml_entry_dataset.csv"),
    )
    args = parser.parse_args()

    trades_rows = read_jsonl(args.trades)
    decisions_rows = read_jsonl(args.decisions)
    spikes_rows = read_jsonl(args.spikes)

    # ── monitor exit 수집: 모든 monitor_events*.jsonl 파일 통합 ──────────────
    all_monitor_rows = read_all_monitor_rows(args.monitor)

    # ── errors.jsonl fallback: position_reconciled_closed + loss_cooldown_armed ─
    errors_path = PROJECT_ROOT / "upbit_agent_v6" / "logs" / "errors.jsonl"
    errors_exits = _collect_errors_exits(errors_path)

    # ── 중복 제거: sell_sent가 이미 있는 (market, 1분 단위 ts)는 reconciled 제외 ─
    sell_sent_keys: set[tuple[str, int]] = set()
    for r in all_monitor_rows:
        if r.get("status") == "sell_sent":
            mkt = str(r.get("market", ""))
            ts = to_float(r.get("ts")) or 0.0
            sell_sent_keys.add((mkt, int(ts // 60)))

    filtered_errors = [
        e for e in errors_exits
        if (e["market"], int(e["ts"] // 60)) not in sell_sent_keys
    ]

    monitor_rows = all_monitor_rows + filtered_errors

    rows = build_dataset(trades_rows, monitor_rows, decisions_rows, spikes_rows)
    args.out_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "entry_ts",
        "market",
        "entry_trigger",
        "rvi",
        "pa",
        "obp",
        "best_share",
        "spread_pct",
        "pullback_ratio",
        "scenario_id",
        "zone",
        "entry_hour_kst",
        "minutes_since_last_entry_market",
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
        "near_spike_age_sec",
        "pre_skip_120s",
        "pre_skip_rvi_low_120s",
        "pre_skip_spread_high_120s",
        "pre_skip_trade_imbalance_low_120s",
        "pre_skip_pullback_imbalance_low_120s",
        "intra_rvi",
        "intra_rvi_projected",
        "rvi_ladder_stage",
        "rvi_ladder_prev_mult",
        "rvi_ladder_required_mult",
        "rvi_ladder_pass",
        "rvi_ladder_triggered",
        # ── 시장 국면 피처 ──────────────────────────────────────────────
        "btc_pct_1h",
        "market_up_ratio",
        # ── SC14 Pre-Spike 특화 피처 ────────────────────────────────────
        "cvd_slope_30s",
        "cvd_10s",
        "cvd_30s",
        "vol_accel_30s",
        "rvi_tick_trend",
    ]
    with args.out_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)

    label_win_available = sum(1 for r in rows if r.get("label_win") is not None)
    label_net_available = sum(1 for r in rows if r.get("label_has_net_krw") == 1)
    print(f"saved={args.out_csv} rows={len(rows)}")
    print(
        "label_win_available={} label_net_krw_available={}".format(
            label_win_available,
            label_net_available,
        )
    )


if __name__ == "__main__":
    main()
