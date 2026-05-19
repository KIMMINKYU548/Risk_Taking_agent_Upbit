from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _run(cmd: list[str]) -> None:
    print("[run]", " ".join(cmd))
    subprocess.run(cmd, check=True)


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        return data
    return {}


def _safe_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _promote_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def main() -> None:
    parser = argparse.ArgumentParser(description="Continuous segment retraining pipeline with promotion gate")
    parser.add_argument("--label-col", type=str, default="label_choppy_uptrend_60m")
    parser.add_argument("--minutes-per-market", type=int, default=1800)
    parser.add_argument("--pause-sec", type=float, default=0.2)
    parser.add_argument("--max-retries", type=int, default=10)
    parser.add_argument("--backoff-sec", type=float, default=0.8)
    parser.add_argument("--auc-min", type=float, default=0.62)
    parser.add_argument("--auc-drop-max", type=float, default=0.01)
    parser.add_argument("--min-test-rows", type=int, default=20000)
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path("upbit_agent_v6/logs"),
    )
    parser.add_argument(
        "--python-bin",
        type=str,
        default=sys.executable,
        help="pipeline 실행용 python 바이너리",
    )
    args = parser.parse_args()

    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    args.log_dir.mkdir(parents=True, exist_ok=True)
    dataset = args.log_dir / f"segment_feature_store_{ts}.csv"
    model = args.log_dir / f"segment_model_{ts}.pkl"
    report = args.log_dir / f"segment_model_report_{ts}.json"
    insights = args.log_dir / f"segment_feature_insights_{ts}.json"
    active_model = args.log_dir / "segment_model.pkl"
    active_report = args.log_dir / "segment_model_report.json"
    active_insights = args.log_dir / "segment_feature_insights.json"
    pointer_path = args.log_dir / "segment_best_model.json"

    _run(
        [
            args.python_bin,
            "scripts/build_segment_feature_store.py",
            "--minutes-per-market",
            str(args.minutes_per_market),
            "--pause-sec",
            str(args.pause_sec),
            "--max-retries",
            str(args.max_retries),
            "--backoff-sec",
            str(args.backoff_sec),
            "--out-csv",
            str(dataset),
        ]
    )
    _run(
        [
            args.python_bin,
            "scripts/train_segment_model.py",
            "--dataset",
            str(dataset),
            "--label-col",
            args.label_col,
            "--out-model",
            str(model),
            "--out-report",
            str(report),
        ]
    )
    _run(
        [
            args.python_bin,
            "scripts/report_segment_insights.py",
            "--dataset",
            str(dataset),
            "--label-col",
            args.label_col,
            "--out-json",
            str(insights),
        ]
    )

    new_rep = _read_json(report)
    new_auc = _safe_float(new_rep.get("auc"))
    new_test_rows = int(_safe_float(new_rep.get("test_rows")) or 0)

    prev_auc = None
    if pointer_path.exists():
        prev = _read_json(pointer_path)
        prev_auc = _safe_float(prev.get("auc"))

    promote = True
    reason = "ok"
    if new_auc is None:
        promote = False
        reason = "new_auc_missing"
    elif new_auc < args.auc_min:
        promote = False
        reason = f"new_auc_below_min({new_auc:.4f}<{args.auc_min:.4f})"
    elif new_test_rows < args.min_test_rows:
        promote = False
        reason = f"test_rows_low({new_test_rows}<{args.min_test_rows})"
    elif prev_auc is not None and new_auc < (prev_auc - args.auc_drop_max):
        promote = False
        reason = f"auc_drop_too_large({new_auc:.4f}<{prev_auc:.4f}-{args.auc_drop_max:.4f})"

    result = {
        "ts_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "label_col": args.label_col,
        "dataset": str(dataset),
        "candidate_model": str(model),
        "candidate_report": str(report),
        "candidate_insights": str(insights),
        "auc": new_auc,
        "test_rows": new_test_rows,
        "prev_auc": prev_auc,
        "promoted": promote,
        "reason": reason,
        "active_model": str(active_model),
        "active_report": str(active_report),
        "active_insights": str(active_insights),
    }

    if promote:
        _promote_file(model, active_model)
        _promote_file(report, active_report)
        _promote_file(insights, active_insights)
        with pointer_path.open("w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=True, indent=2)
        print(f"[promoted] auc={new_auc:.4f} test_rows={new_test_rows} -> active files updated")
    else:
        fail_path = args.log_dir / f"segment_candidate_rejected_{ts}.json"
        with fail_path.open("w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=True, indent=2)
        print(f"[rejected] {reason}")
        print(f"[kept] existing active files unchanged")
        print(f"[saved] {fail_path}")


if __name__ == "__main__":
    main()
