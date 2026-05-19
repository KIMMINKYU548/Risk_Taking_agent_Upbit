#!/usr/bin/env python3
"""
sc10_propagator.py — SC10 최적 파라미터 자동 전파기

Shadow 데이터에서 SC10 변형들의 EV/WR을 분석하고,
가장 성과 좋은 변형의 파라미터를 best_sc10_params.json에 기록합니다.

메인 에이전트와 모니터가 이 파일을 hot-reload하여 실거래에 자동 반영합니다.

선택 기준 (우선순위):
  1. min_samples 이상 + EV > 0 + WR > min_wr 중 EV가 가장 높은 변형
  2. 조건 충족 없으면 → T1 (가장 많은 샘플, 소폭 양의 EV) 폴백
  3. T1도 음의 EV면 → SC10 비활성화 신호 출력 (기존 파일 유지)

Usage:
  python scripts/sc10_propagator.py
  python scripts/sc10_propagator.py --min-samples 30 --min-wr 0.40
  python scripts/sc10_propagator.py --dry-run      # 분석만, 파일 미작성
"""

import argparse
import json
import logging
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
log = logging.getLogger("sc10_propagator")

# ── 경로 기본값 ──────────────────────────────────────────────────────────────
ROOT_DIR = Path(__file__).resolve().parent.parent
SHADOW_JSONL = ROOT_DIR / "upbit_agent_v6" / "logs" / "shadow_entry_dataset.jsonl"
REGISTRY_JSON = ROOT_DIR / "upbit_agent_v6" / "logs" / "scenario_registry.json"
OUTPUT_JSON = ROOT_DIR / "upbit_agent_v6" / "config" / "best_sc10_params.json"

# SC10 base 기본 파라미터 (fallback용)
BASE_SC10_PARAMS = {
    "entry": {"pct_1h_min": 0.006, "rvi_min": 0.96, "max_spread_pct": 0.005},
    "exit": {"tp_pct": 0.012, "sl_pct": 0.012, "trailing_start_pct": 0.008,
             "trailing_stop_pct": 0.006, "max_hold_sec": 900.0, "time_stop_max_pnl_pct": 0.008},
    "allowed_hours": "1,2,4,6,9,10,11,14,15,16,18",
    "cooldown_sec": 300.0,
}


def _compute_allowed_hours(
    shadow_path: Path,
    lookback_days: int = 7,
    min_n_per_hour: int = 10,
    fallback: str = "1,2,5,6,9,10,11,14,16,18,19",
) -> str:
    """
    shadow 데이터에서 SC10 시간대별 EV를 집계하여
    EV > 0 이고 n >= min_n_per_hour 인 시간대를 자동 선택.

    데이터 부족 시 fallback 문자열 반환.
    """
    cutoff_ts = time.time() - lookback_days * 86400
    hour_stats: dict[int, dict] = {h: {"n": 0, "win": 0, "pnl": 0.0} for h in range(24)}

    if not shadow_path.exists():
        return fallback

    with shadow_path.open("r", encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
                if not d.get("scenario_id", "").startswith("SC10"):
                    continue
                ts = float(d.get("entry_ts") or d.get("ts") or 0)
                if ts < cutoff_ts:
                    continue
                h = datetime.fromtimestamp(ts, KST).hour
                pnl = float(d.get("label_net_pnl_krw") or 0)
                win = 1 if d.get("label_win") == 1 else 0
                hour_stats[h]["n"] += 1
                hour_stats[h]["win"] += win
                hour_stats[h]["pnl"] += pnl
            except Exception:
                continue

    # EV > 0 이고 n >= min_n_per_hour 인 시간대 선택
    good_hours = []
    for h, m in hour_stats.items():
        n = m["n"]
        ev = m["pnl"] / n if n > 0 else 0.0
        if n >= min_n_per_hour and ev > 0:
            good_hours.append(h)

    if len(good_hours) < 4:
        # 데이터 부족 → fallback (최소 4개 시간대 보장)
        log.info(f"[allowed_hours] 유효 시간대 {len(good_hours)}개 → fallback 사용: {fallback}")
        return fallback

    result = ",".join(str(h) for h in sorted(good_hours))
    log.info(f"[allowed_hours] 데이터 기반 자동 선택: {result}  ({len(good_hours)}개 시간대)")
    return result


def _load_shadow_stats(shadow_path: Path, lookback_days: int = 7) -> dict[str, dict]:
    """
    shadow_entry_dataset.jsonl에서 SC10 변형별 EV/WR 집계.
    최근 lookback_days 이내 데이터만 사용.
    """
    cutoff_ts = time.time() - lookback_days * 86400
    sc_stats: dict[str, dict] = defaultdict(lambda: {"n": 0, "win": 0, "pnl": 0.0})

    if not shadow_path.exists():
        log.warning(f"shadow 파일 없음: {shadow_path}")
        return {}

    with shadow_path.open("r", encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
                sid = d.get("scenario_id", "")
                if not sid.startswith("SC10"):
                    continue
                ts = float(d.get("entry_ts") or d.get("ts") or 0)
                if ts < cutoff_ts:
                    continue
                pnl = float(d.get("label_net_pnl_krw") or 0)
                win = 1 if d.get("label_win") == 1 else 0
                sc_stats[sid]["n"] += 1
                sc_stats[sid]["win"] += win
                sc_stats[sid]["pnl"] += pnl
            except Exception:
                continue

    # EV/WR 계산
    for sid, m in sc_stats.items():
        n = m["n"]
        m["ev"] = m["pnl"] / n if n > 0 else 0.0
        m["wr"] = m["win"] / n if n > 0 else 0.0

    return dict(sc_stats)


def _load_registry(registry_path: Path) -> dict[str, dict]:
    """
    scenario_registry.json에서 SC10 변형 정의 로드.
    {scenario_id: {entry_params, exit_params, status}} 형태로 반환.
    """
    if not registry_path.exists():
        return {}

    reg = json.loads(registry_path.read_text(encoding="utf-8"))
    result: dict[str, dict] = {}

    # auto_scenarios
    for s in reg.get("auto_scenarios", []):
        sid = s.get("id", "")
        if not sid.startswith("SC10"):
            continue
        if s.get("status", "active") == "archived":
            continue
        params = s.get("params", {})
        result[sid] = {
            "entry": {
                "pct_1h_min": float(params.get("pct_1h_min", 0.006)),
                "rvi_min": float(params.get("rvi_min", 0.96)),
                "max_spread_pct": float(params.get("spread_max", 0.005)),
            },
            "exit": {
                "tp_pct": float(s.get("tp_pct", 0.012)),
                "sl_pct": float(s.get("sl_pct", 0.012)),
                "trailing_start_pct": 0.008,  # shadow에 없으므로 기본값
                "trailing_stop_pct": 0.006,
                "max_hold_sec": float(s.get("max_hold_sec", 900.0)),
                "time_stop_max_pnl_pct": 0.008,
            },
            "cooldown_sec": float(s.get("min_cooldown_sec", 300.0)),
            "generation": s.get("generation", 1),
        }

    # base SC10 (코드 정의 기반)
    if "SC10_MTF_TREND_ENTRY" not in result:
        result["SC10_MTF_TREND_ENTRY"] = {
            "entry": {"pct_1h_min": 0.005, "rvi_min": 0.8, "max_spread_pct": 0.005},
            "exit": {"tp_pct": 0.012, "sl_pct": 0.012, "trailing_start_pct": 0.008,
                     "trailing_stop_pct": 0.006, "max_hold_sec": 900.0, "time_stop_max_pnl_pct": 0.008},
            "cooldown_sec": 300.0,
            "generation": 0,
        }

    return result


def _select_best(
    stats: dict[str, dict],
    registry: dict[str, dict],
    min_samples: int,
    min_wr: float,
    min_ev: float,
) -> tuple[str | None, dict | None]:
    """
    선택 기준:
      1. min_samples 이상 + EV >= min_ev + WR >= min_wr → EV 내림차순
      2. 조건 완화: min_samples//2 이상 + EV > 0 + WR >= min_wr - 0.05
      3. T1 폴백 (샘플 가장 많고 소폭 양의 EV 가능)
    """
    candidates = []
    for sid, m in stats.items():
        if sid not in registry:
            continue
        n, ev, wr = m["n"], m["ev"], m["wr"]
        if n >= min_samples and ev >= min_ev and wr >= min_wr:
            candidates.append((ev, n, sid))

    if candidates:
        candidates.sort(reverse=True)
        best_sid = candidates[0][2]
        log.info(f"[선택] 기준 충족: {best_sid} n={stats[best_sid]['n']} EV={stats[best_sid]['ev']:+.1f}원 WR={stats[best_sid]['wr']:.1%}")
        return best_sid, registry[best_sid]

    # 완화 조건
    soft_candidates = []
    for sid, m in stats.items():
        if sid not in registry:
            continue
        n, ev, wr = m["n"], m["ev"], m["wr"]
        if n >= max(min_samples // 2, 20) and ev > 0 and wr >= (min_wr - 0.05):
            soft_candidates.append((ev, n, sid))

    if soft_candidates:
        soft_candidates.sort(reverse=True)
        best_sid = soft_candidates[0][2]
        log.info(f"[선택] 완화 조건 충족: {best_sid} n={stats[best_sid]['n']} EV={stats[best_sid]['ev']:+.1f}원 WR={stats[best_sid]['wr']:.1%}")
        return best_sid, registry[best_sid]

    # T1 폴백
    t1_id = "SC10_MTF_TREND_ENTRY_T1"
    if t1_id in stats and t1_id in registry and stats[t1_id]["ev"] > 0:
        log.info(f"[선택] T1 폴백: n={stats[t1_id]['n']} EV={stats[t1_id]['ev']:+.1f}원")
        return t1_id, registry[t1_id]

    log.warning("[선택] 조건 충족 변형 없음 → 기존 파라미터 유지")
    return None, None


def run(args: argparse.Namespace) -> None:
    stats = _load_shadow_stats(args.shadow_jsonl, lookback_days=args.lookback_days)
    registry = _load_registry(args.registry_json)

    # ── 데이터 기반 allowed_hours 자동 계산 ─────────────────────────────
    allowed_hours = _compute_allowed_hours(
        args.shadow_jsonl,
        lookback_days=args.lookback_days,
        min_n_per_hour=args.min_n_per_hour,
    )

    if not stats:
        log.warning("shadow 데이터 없음 → 종료")
        return

    # ── 현황 출력 ─────────────────────────────────────────────────────────
    log.info("── SC10 변형 성과 현황 ──────────────────────────────────────────")
    for sid in sorted(stats.keys(), key=lambda x: -stats[x]["ev"]):
        m = stats[sid]
        in_reg = "✓" if sid in registry else "✗"
        log.info(
            f"  {in_reg} {sid:<38} n={m['n']:4} WR={m['wr']:.0%} EV={m['ev']:>+8.1f}원/건"
        )
    log.info("─────────────────────────────────────────────────────────────────")

    # ── 최적 변형 선택 ───────────────────────────────────────────────────
    best_sid, best_def = _select_best(
        stats, registry,
        min_samples=args.min_samples,
        min_wr=args.min_wr,
        min_ev=args.min_ev,
    )

    if best_sid is None or best_def is None:
        log.info("최적 변형 없음 → best_sc10_params.json 미갱신")
        return

    m = stats[best_sid]
    output = {
        "updated_ts": time.time(),
        "updated_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
        "source_scenario": best_sid,
        "sample_n": m["n"],
        "shadow_ev_per_trade": round(m["ev"], 2),
        "shadow_win_rate": round(m["wr"], 4),
        "enabled": True,
        "entry": best_def["entry"],
        "exit": best_def["exit"],
        "cooldown_sec": best_def.get("cooldown_sec", 300.0),
        "allowed_hours": allowed_hours,
    }

    if args.dry_run:
        log.info("[DRY-RUN] 출력 내용:")
        log.info(json.dumps(output, indent=2, ensure_ascii=False))
        return

    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(
        json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    log.info(
        f"[저장] {args.output_json}\n"
        f"  소스: {best_sid}  n={m['n']}  EV={m['ev']:+.1f}원  WR={m['wr']:.1%}\n"
        f"  진입: pct_1h>={output['entry']['pct_1h_min']}  rvi>={output['entry']['rvi_min']}\n"
        f"  청산: tp={output['exit']['tp_pct']:.4f}  sl={output['exit']['sl_pct']:.4f}  hold={output['exit']['max_hold_sec']:.0f}s"
    )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    p = argparse.ArgumentParser(description="SC10 최적 파라미터 자동 전파기")
    p.add_argument("--shadow-jsonl", type=Path, default=SHADOW_JSONL)
    p.add_argument("--registry-json", type=Path, default=REGISTRY_JSON)
    p.add_argument("--output-json", type=Path, default=OUTPUT_JSON)
    p.add_argument("--lookback-days", type=int, default=7,
                   help="분석 대상 최근 N일 (기본: 7)")
    p.add_argument("--min-samples", type=int, default=50,
                   help="최소 샘플 수 (기본: 50)")
    p.add_argument("--min-n-per-hour", type=int, default=10,
                   help="시간대별 최소 샘플 수 (allowed_hours 자동 계산, 기본: 10)")
    p.add_argument("--min-wr", type=float, default=0.42,
                   help="최소 승률 (기본: 0.42)")
    p.add_argument("--min-ev", type=float, default=10.0,
                   help="최소 EV 원/건 (기본: 10.0)")
    p.add_argument("--dry-run", action="store_true",
                   help="분석만 수행, 파일 미작성")
    args = p.parse_args()
    run(args)


if __name__ == "__main__":
    main()
