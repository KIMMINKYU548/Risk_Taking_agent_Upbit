#!/usr/bin/env python3
"""
auto_param_tuner.py
====================
AI 학습 결과(feature insights + model report)를 바탕으로
run_balanced.sh 파라미터를 자동으로 조정하는 스크립트.

호출 흐름:
  retrain_entry_pipeline.py (모델 승격 후)
    → auto_param_tuner.py
      → entry_feature_insights_pullback.json 읽기
      → ml_entry_model_report_*.json 읽기
      → 파라미터 최적값 계산
      → upbit_agent_v6/config/auto_params.json 저장
      → run_balanced.sh 파라미터 업데이트 (안전 가드 적용)
      → 에이전트 재시작 (--restart 플래그 시)

안전 가드:
  - 각 파라미터는 1회 조정 시 최대 ±15% 변경
  - 최소/최대 경계값 항상 유지
  - 최소 N개 샘플 있을 때만 해당 feature 반영
  - 변경 이력을 auto_params_history.json에 기록
"""

import argparse
import json
import re
import subprocess
import sys
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path

# ── 파라미터 정의 ─────────────────────────────────────────────────────────────
# feature_name → (run_balanced.sh 파라미터명, 방향, min_val, max_val)
# 방향: "worst_hi" = worst band 상한이 이 파라미터의 max 기준 (imbalance 등)
#       "best_lo"  = best band 하한이 이 파라미터의 min 기준 (pa, pct60 등)
FEATURE_PARAM_MAP = {
    "trade_imbalance": {
        "param": "pullback-imbalance-max",
        "direction": "worst_lo",   # worst band의 lo값을 기준으로 상한 설정
        "sh_flag": "--pullback-imbalance-max",
        "min": 8.0,
        "max": 40.0,
        "default": 22.0,
    },
    "pa": {
        "param": "pullback-entry-pa-min",
        "direction": "worst_hi",   # worst band의 hi값 이상을 피함 → min 기준
        "sh_flag": "--pullback-entry-pa-min",
        "min": 0.0,
        "max": 0.001,
        "default": 0.00031,
    },
    "pct_change_60s": {
        "param": "pullback-entry-pct-change-min",
        "direction": "worst_hi",   # worst band의 hi값 이하를 피함
        "sh_flag": "--pullback-entry-pct-change-min",
        "min": 0.0025,
        "max": 0.015,
        "default": 0.0040,
    },
    "rvi": {
        "param": "pullback-entry-rvi-max",
        "direction": "best_hi",    # best band의 hi값을 상한으로 설정
        "sh_flag": "--pullback-entry-rvi-max",
        "min": 4.0,
        "max": 20.0,
        "default": 10.0,
    },
}

# ai-gate-threshold는 모델의 rec_threshold 기반으로 별도 처리
AI_GATE_THRESHOLD_MIN = 0.55
AI_GATE_THRESHOLD_MAX = 0.80
AI_GATE_THRESHOLD_DEFAULT = 0.65
AI_GATE_CHANGE_MAX = 0.05   # 1회 최대 ±0.05

# pullback-min-ratio는 stop_loss_ratio 기반으로 조정
PB_MIN_RATIO_DEFAULT = 0.16
PB_MIN_RATIO_MIN = 0.10
PB_MIN_RATIO_MAX = 0.28

MAX_CHANGE_PCT = 0.15        # 1회 최대 ±15%
MIN_SAMPLES_FOR_FEATURE = 10  # 반영에 필요한 최소 샘플 수


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception as e:
        print(f"[경고] JSON 로드 실패 {path}: {e}")
        return {}


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def apply_max_change(current: float, new_val: float, max_pct: float) -> float:
    """현재값에서 max_pct 이상 변경 불가"""
    delta = new_val - current
    max_delta = abs(current) * max_pct
    if max_delta < 1e-9:
        max_delta = abs(new_val) * max_pct + 1e-9
    delta = clamp(delta, -max_delta, max_delta)
    return current + delta


def compute_feature_suggestions(insights: dict) -> dict:
    """feature insights에서 파라미터 권고값 계산"""
    suggestions = {}
    features = insights.get("features", [])

    for feat_info in features:
        fname = feat_info.get("feature")
        if fname not in FEATURE_PARAM_MAP:
            continue

        cfg = FEATURE_PARAM_MAP[fname]
        bands = feat_info.get("bands", [])
        best = feat_info.get("best_band_by_avg_sum_exit_pnl_pct")
        worst = feat_info.get("worst_band_by_avg_sum_exit_pnl_pct")

        if best is None or worst is None:
            continue

        best_n = best.get("n", 0)
        worst_n = worst.get("n", 0)
        if best_n < MIN_SAMPLES_FOR_FEATURE or worst_n < MIN_SAMPLES_FOR_FEATURE:
            print(f"  [{fname}] 샘플 부족 (best={best_n}, worst={worst_n}) → 스킵")
            continue

        direction = cfg["direction"]
        new_val = None
        rationale = ""

        if direction == "worst_lo":
            # worst band의 lo값을 파라미터 상한으로 → imbalance-max
            # worst band의 lo이하로만 진입하도록
            new_val = worst.get("lo", cfg["default"])
            # 여유 10% 추가 (너무 타이트하지 않게)
            new_val = new_val * 1.05
            rationale = f"worst_band_lo={worst.get('lo'):.4f} → {cfg['param']}={new_val:.4f}"

        elif direction == "worst_hi":
            # worst band의 hi값 이상을 요구 → pa-min, pct-change-min
            new_val = worst.get("hi", cfg["default"])
            # 여유 5% 추가
            new_val = new_val * 1.05
            rationale = f"worst_band_hi={worst.get('hi'):.6f} → {cfg['param']}={new_val:.6f}"

        elif direction == "best_hi":
            # best band의 hi값을 상한으로 → rvi-max
            new_val = best.get("hi", cfg["default"])
            rationale = f"best_band_hi={best.get('hi'):.4f} → {cfg['param']}={new_val:.4f}"

        elif direction == "best_lo":
            # best band의 lo값을 하한으로
            new_val = best.get("lo", cfg["default"])
            rationale = f"best_band_lo={best.get('lo'):.6f} → {cfg['param']}={new_val:.6f}"

        if new_val is not None:
            new_val = clamp(new_val, cfg["min"], cfg["max"])
            suggestions[fname] = {
                "param": cfg["param"],
                "sh_flag": cfg["sh_flag"],
                "suggested_raw": new_val,
                "min": cfg["min"],
                "max": cfg["max"],
                "default": cfg["default"],
                "rationale": rationale,
                "best_win_rate": best.get("win_rate_pct"),
                "worst_win_rate": worst.get("win_rate_pct"),
            }
            print(f"  [{fname}] {rationale}")

    return suggestions


def compute_ai_gate_suggestion(report: dict) -> float | None:
    """모델 report의 rec_threshold 기반으로 ai-gate-threshold 권고"""
    rec = report.get("recommended_threshold")
    if rec is None:
        return None

    # rec_threshold는 모델의 최적 임계값
    # 안전을 위해 살짝 위로 올림 (rec + 0.02)
    suggested = rec + 0.02
    suggested = clamp(suggested, AI_GATE_THRESHOLD_MIN, AI_GATE_THRESHOLD_MAX)
    print(f"  [ai_gate] rec_threshold={rec:.4f} → suggested={suggested:.4f}")
    return suggested


def compute_min_ratio_suggestion(insights: dict) -> float | None:
    """stop_loss_ratio 기반으로 pullback-min-ratio 조정"""
    overall = insights.get("overall", {})
    sl_ratio = overall.get("stop_loss_ratio")
    if sl_ratio is None:
        return None

    # SL 비율이 높을수록 더 좋은 진입 조건 필요 → min-ratio를 올려서 더 깊은 pullback 요구
    # SL 비율이 낮으면 완화해도 됨
    if sl_ratio > 0.60:
        # SL 60% 이상: min-ratio 소폭 상향 (더 깊은 pullback)
        suggestion = PB_MIN_RATIO_DEFAULT * 1.10
        print(f"  [pullback-min-ratio] SL비율={sl_ratio:.2f} (높음) → min-ratio 상향: {suggestion:.3f}")
    elif sl_ratio < 0.40:
        # SL 40% 이하: min-ratio 소폭 하향 (기회 확대)
        suggestion = PB_MIN_RATIO_DEFAULT * 0.90
        print(f"  [pullback-min-ratio] SL비율={sl_ratio:.2f} (낮음) → min-ratio 하향: {suggestion:.3f}")
    else:
        print(f"  [pullback-min-ratio] SL비율={sl_ratio:.2f} (정상 범위) → 변경 없음")
        return None

    return clamp(suggestion, PB_MIN_RATIO_MIN, PB_MIN_RATIO_MAX)


def read_current_params(sh_path: Path) -> dict:
    """run_balanced.sh에서 현재 pullback_heavy 프로파일 파라미터 추출"""
    content = sh_path.read_text()
    current = {}

    patterns = {
        "pullback-imbalance-max": r'--pullback-imbalance-max\s+([\d.]+)',
        "pullback-entry-pa-min": r'--pullback-entry-pa-min\s+([-\d.]+)',
        "pullback-entry-pct-change-min": r'--pullback-entry-pct-change-min\s+([\d.]+)',
        "pullback-entry-rvi-max": r'--pullback-entry-rvi-max\s+([\d.]+)',
        "ai-gate-threshold": r'--ai-gate-threshold\s+([\d.]+)',
        "pullback-min-ratio": r'--pullback-min-ratio\s+([\d.]+)',
    }

    for param, pattern in patterns.items():
        # pullback_heavy 섹션에서 마지막 매칭값 사용
        matches = re.findall(pattern, content)
        if matches:
            current[param] = float(matches[-1])

    return current


def update_sh_param(content: str, sh_flag: str, new_val: float, fmt: str = "auto") -> str:
    """run_balanced.sh에서 특정 파라미터값 업데이트"""
    if fmt == "auto":
        # 값의 크기에 따라 자동 포맷
        if abs(new_val) < 0.01:
            fmt_str = f"{new_val:.6f}"
        elif abs(new_val) < 1.0:
            fmt_str = f"{new_val:.4f}"
        else:
            fmt_str = f"{new_val:.2f}"
    else:
        fmt_str = fmt.format(new_val)

    # 플래그 뒤의 숫자 교체 (공백 후 숫자)
    flag_escaped = re.escape(sh_flag)
    pattern = rf'({flag_escaped}\s+)([-\d.]+)'
    new_content = re.sub(pattern, rf'\g<1>{fmt_str}', content)

    if new_content == content:
        print(f"  [경고] {sh_flag} 교체 실패 (패턴 미발견)")

    return new_content


def save_history(history_path: Path, changes: dict, insights_summary: dict):
    """변경 이력 저장"""
    history = []
    if history_path.exists():
        try:
            history = json.loads(history_path.read_text())
        except Exception:
            history = []

    entry = {
        "ts": time.time(),
        "datetime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "changes": changes,
        "insights_summary": insights_summary,
    }
    history.append(entry)

    # 최근 50개만 유지
    history = history[-50:]
    history_path.write_text(json.dumps(history, indent=2, ensure_ascii=False))
    print(f"  [이력] {history_path} 저장 ({len(history)}건)")


def main():
    parser = argparse.ArgumentParser(description="AI 학습 결과 기반 자동 파라미터 튜닝")
    parser.add_argument(
        "--insights",
        type=Path,
        default=Path("upbit_agent_v6/logs/entry_feature_insights_pullback.json"),
        help="feature insights JSON 경로",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="모델 report JSON 경로 (자동 탐색 시 생략 가능)",
    )
    parser.add_argument(
        "--sh",
        type=Path,
        default=Path("scripts/run_balanced.sh"),
        help="run_balanced.sh 경로",
    )
    parser.add_argument(
        "--out-params",
        type=Path,
        default=Path("upbit_agent_v6/config/auto_params.json"),
        help="결과 파라미터 JSON 저장 경로",
    )
    parser.add_argument(
        "--history",
        type=Path,
        default=Path("upbit_agent_v6/logs/auto_params_history.json"),
        help="변경 이력 저장 경로",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="실제 파일 변경 없이 제안값만 출력",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="변경 후 에이전트 재시작 (현재 프로세스 종료 후 재시작)",
    )
    parser.add_argument(
        "--min-overall-n",
        type=int,
        default=30,
        help="전체 샘플 수 최소값 (이 미만이면 파라미터 변경 안함)",
    )
    parser.add_argument(
        "--min-win-rate",
        type=float,
        default=0.0,
        help="전체 승률이 이 미만이면 ai-gate-threshold 강화",
    )
    args = parser.parse_args()

    print("=" * 60)
    print(f"[AutoParamTuner] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    # ── 1. Insights 로드 ──────────────────────────────────────────────────────
    insights = load_json(args.insights)
    if not insights:
        print("[오류] insights 파일을 읽을 수 없음. 종료.")
        sys.exit(1)

    overall = insights.get("overall", {})
    total_n = overall.get("n", 0)
    overall_win_rate = overall.get("win_rate_pct", 0)
    sl_ratio = overall.get("stop_loss_ratio", 0)
    avg_pnl = overall.get("avg_sum_exit_pnl_pct", 0)

    print(f"\n[데이터 요약]")
    print(f"  전체 샘플: {total_n}건")
    print(f"  승률: {overall_win_rate:.1f}%")
    print(f"  SL 비율: {sl_ratio:.2f}")
    print(f"  평균 PnL: {avg_pnl:.4f}%")

    if total_n < args.min_overall_n:
        print(f"\n[경고] 샘플 수 부족 ({total_n} < {args.min_overall_n}). 파라미터 변경 안함.")
        sys.exit(0)

    # ── 2. 모델 Report 로드 ───────────────────────────────────────────────────
    report = {}
    if args.report and args.report.exists():
        report = load_json(args.report)
    else:
        # 최신 report 자동 탐색
        log_dir = Path("upbit_agent_v6/logs")
        reports = sorted(log_dir.glob("ml_entry_model_report_*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
        if reports:
            report = load_json(reports[0])
            print(f"\n[모델 Report] {reports[0].name} 사용")

    # ── 3. 현재 파라미터 읽기 ──────────────────────────────────────────────────
    if not args.sh.exists():
        print(f"[오류] {args.sh} 파일 없음")
        sys.exit(1)

    current_params = read_current_params(args.sh)
    print(f"\n[현재 파라미터]")
    for k, v in current_params.items():
        print(f"  {k}: {v}")

    # ── 4. Feature Insights → 파라미터 제안 ───────────────────────────────────
    print(f"\n[Feature Insights 분석]")
    suggestions = compute_feature_suggestions(insights)

    # AI Gate Threshold
    ai_gate_suggested = compute_ai_gate_suggestion(report)

    # pullback-min-ratio
    min_ratio_suggested = compute_min_ratio_suggestion(insights)

    # ── 5. 안전 가드 적용 + 최종 변경값 계산 ────────────────────────────────────
    print(f"\n[안전 가드 적용 (최대 ±{MAX_CHANGE_PCT*100:.0f}% 변경)]")
    final_changes = {}

    for fname, sug in suggestions.items():
        param = sug["param"]
        raw = sug["suggested_raw"]
        current = current_params.get(param, sug["default"])

        # 안전 가드: 최대 변경 제한
        safe_val = apply_max_change(current, raw, MAX_CHANGE_PCT)
        safe_val = clamp(safe_val, sug["min"], sug["max"])

        direction_str = "↑" if safe_val > current else ("↓" if safe_val < current else "=")
        print(f"  {param}: {current:.6f} → {safe_val:.6f} {direction_str} (raw제안={raw:.6f})")

        if abs(safe_val - current) > 1e-9:
            final_changes[param] = {
                "sh_flag": sug["sh_flag"],
                "old": current,
                "new": safe_val,
                "rationale": sug["rationale"],
            }

    # AI Gate Threshold 처리
    if ai_gate_suggested is not None:
        current_thresh = current_params.get("ai-gate-threshold", AI_GATE_THRESHOLD_DEFAULT)
        safe_thresh = apply_max_change(current_thresh, ai_gate_suggested, AI_GATE_CHANGE_MAX / current_thresh)
        safe_thresh = clamp(safe_thresh, AI_GATE_THRESHOLD_MIN, AI_GATE_THRESHOLD_MAX)
        direction_str = "↑" if safe_thresh > current_thresh else ("↓" if safe_thresh < current_thresh else "=")
        print(f"  ai-gate-threshold: {current_thresh:.4f} → {safe_thresh:.4f} {direction_str}")
        if abs(safe_thresh - current_thresh) > 0.001:
            final_changes["ai-gate-threshold"] = {
                "sh_flag": "--ai-gate-threshold",
                "old": current_thresh,
                "new": safe_thresh,
                "rationale": f"rec_threshold 기반 제안={ai_gate_suggested:.4f}",
            }

    # pullback-min-ratio 처리
    if min_ratio_suggested is not None:
        current_ratio = current_params.get("pullback-min-ratio", PB_MIN_RATIO_DEFAULT)
        safe_ratio = apply_max_change(current_ratio, min_ratio_suggested, MAX_CHANGE_PCT)
        safe_ratio = clamp(safe_ratio, PB_MIN_RATIO_MIN, PB_MIN_RATIO_MAX)
        direction_str = "↑" if safe_ratio > current_ratio else ("↓" if safe_ratio < current_ratio else "=")
        print(f"  pullback-min-ratio: {current_ratio:.4f} → {safe_ratio:.4f} {direction_str}")
        if abs(safe_ratio - current_ratio) > 0.001:
            final_changes["pullback-min-ratio"] = {
                "sh_flag": "--pullback-min-ratio",
                "old": current_ratio,
                "new": safe_ratio,
                "rationale": f"SL비율={sl_ratio:.2f} 기반",
            }

    # ── 6. 변경 요약 출력 ────────────────────────────────────────────────────
    print(f"\n[최종 변경 사항] ({len(final_changes)}건)")
    if not final_changes:
        print("  변경 없음 (현재 파라미터 최적 상태)")
    else:
        for param, chg in final_changes.items():
            print(f"  ✏️  {param}: {chg['old']:.6f} → {chg['new']:.6f}")
            print(f"       근거: {chg['rationale']}")

    # ── 7. Dry-run이면 종료 ───────────────────────────────────────────────────
    if args.dry_run:
        print("\n[Dry-run 모드: 실제 변경 없음]")
        # out-params 저장
        result = {
            "ts": time.time(),
            "datetime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "dry_run": True,
            "overall": overall,
            "final_changes": final_changes,
        }
        args.out_params.parent.mkdir(parents=True, exist_ok=True)
        args.out_params.write_text(json.dumps(result, indent=2, ensure_ascii=False))
        print(f"  제안값 저장: {args.out_params}")
        return

    if not final_changes:
        print("\n변경 없으므로 파일 수정 건너뜀.")
        return

    # ── 8. run_balanced.sh 실제 업데이트 ─────────────────────────────────────
    print(f"\n[run_balanced.sh 업데이트]")
    content = args.sh.read_text()
    original_content = content

    for param, chg in final_changes.items():
        content = update_sh_param(content, chg["sh_flag"], chg["new"])
        print(f"  {chg['sh_flag']} → {chg['new']:.6f}")

    # 백업
    backup_path = args.sh.with_suffix(".sh.bak")
    backup_path.write_text(original_content)
    print(f"  백업: {backup_path}")

    # 저장
    args.sh.write_text(content)
    print(f"  저장 완료: {args.sh}")

    # ── 9. auto_params.json 저장 ──────────────────────────────────────────────
    result = {
        "ts": time.time(),
        "datetime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "dry_run": False,
        "overall": overall,
        "final_changes": final_changes,
    }
    args.out_params.parent.mkdir(parents=True, exist_ok=True)
    args.out_params.write_text(json.dumps(result, indent=2, ensure_ascii=False))
    print(f"  auto_params 저장: {args.out_params}")

    # ── 10. 이력 저장 ──────────────────────────────────────────────────────────
    save_history(
        args.history,
        final_changes,
        {
            "n": total_n,
            "win_rate_pct": overall_win_rate,
            "sl_ratio": sl_ratio,
            "avg_pnl": avg_pnl,
        },
    )

    # ── 11. 에이전트 재시작 ────────────────────────────────────────────────────
    if args.restart:
        print("\n[에이전트 재시작]")
        # 현재 실행 중인 main.py 프로세스 찾기
        result = subprocess.run(
            ["pgrep", "-f", "main.py.*run"],
            capture_output=True, text=True
        )
        pids = result.stdout.strip().split("\n")
        for pid in pids:
            pid = pid.strip()
            if pid:
                print(f"  PID {pid} 종료 중...")
                subprocess.run(["kill", "-SIGTERM", pid])

        time.sleep(3)
        print("  run_balanced.sh both pullback_heavy 재시작...")
        subprocess.Popen(
            ["bash", "scripts/run_balanced.sh", "both", "pullback_heavy"],
            stdout=open("/tmp/upbit_agent_auto_restart.log", "w"),
            stderr=subprocess.STDOUT,
        )
        print("  재시작 완료 (백그라운드)")
    else:
        print("\n[참고] --restart 플래그 없이 실행 → 에이전트 수동 재시작 필요")
        print("  다음 거래 세션부터 새 파라미터 적용됨")

    print("\n✅ 완료")


if __name__ == "__main__":
    main()
