from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    root_str = str(PROJECT_ROOT)
    current = env.get("PYTHONPATH", "")
    paths = [p for p in current.split(os.pathsep) if p]
    if root_str not in paths:
        paths.insert(0, root_str)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


def _run(cmd: list[str]) -> None:
    print("[run]", " ".join(cmd))
    subprocess.run(cmd, check=True, env=_subprocess_env())


def _run_capture(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    print("[run]", " ".join(cmd))
    proc = subprocess.run(
        cmd,
        check=False,
        text=True,
        capture_output=True,
        env=_subprocess_env(),
    )
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, end="")
    return proc


def _merge_csvs(paths: list[Path], out: Path, shadow_weight: float = 0.30) -> None:
    """
    여러 CSV를 하나로 병합.
    shadow_entry_dataset.csv의 경우 data_source 컬럼으로 식별하여 별도 처리 가능.
    """
    import csv as _csv
    rows: list[dict] = []
    fieldnames_set: list[str] = []
    for p in paths:
        if not p.exists():
            continue
        with p.open("r", encoding="utf-8") as f:
            reader = _csv.DictReader(f)
            for row in reader:
                if not fieldnames_set and reader.fieldnames:
                    fieldnames_set = list(reader.fieldnames)
                rows.append(row)
    if not rows:
        return
    if not fieldnames_set:
        fieldnames_set = list(rows[0].keys())
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = _csv.DictWriter(f, fieldnames=fieldnames_set, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"[merge_csvs] {len(rows)} rows → {out}")


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def _safe_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _promote(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _normalize_trigger_key(triggers: str) -> str:
    items = sorted({t.strip().lower() for t in str(triggers).split(",") if t.strip()})
    return "_".join(items) if items else "all"


def main() -> None:
    parser = argparse.ArgumentParser(description="Continuous entry retraining pipeline with weak labels")
    parser.add_argument("--python-bin", type=str, default=sys.executable)
    parser.add_argument("--hours", type=float, default=72.0, help="weak label 후보 샘플 로그 시간")
    parser.add_argument("--max-markets", type=int, default=100)
    parser.add_argument("--min-24h-value-krw", type=float, default=3_000_000_000.0)
    parser.add_argument("--minutes-per-market", type=int, default=4320)
    parser.add_argument("--max-candidates-per-market", type=int, default=1500)
    parser.add_argument("--candidate-min-gap-sec", type=float, default=20.0)
    parser.add_argument("--weak-weight", type=float, default=0.25)
    parser.add_argument(
        "--insight-bins",
        type=int,
        default=5,
        help="지표 구간 인사이트 리포트 quantile bin 수",
    )
    parser.add_argument(
        "--insight-min-samples",
        type=int,
        default=8,
        help="지표 구간 인사이트 리포트 최소 표본 수",
    )
    parser.add_argument(
        "--weak-sources",
        type=str,
        default="decision_skip",
        help="weak 데이터 소스 CSV(decision_skip,spike). pullback 학습은 decision_skip 권장",
    )
    parser.add_argument(
        "--default-unknown-trigger",
        type=str,
        default="pullback",
        choices=["unknown", "pullback", "breakout"],
        help="weak 데이터 trigger 추론 실패 시 기본값",
    )
    parser.add_argument(
        "--allowed-triggers",
        type=str,
        default="pullback",
        help="entry 모델 학습 대상 trigger CSV (기본: pullback)",
    )
    parser.add_argument(
        "--fallback-allowed-triggers",
        type=str,
        default="pullback,breakout",
        help="라벨 부족 시 재시도할 trigger CSV",
    )
    parser.add_argument("--test-ratio", type=float, default=0.2)
    parser.add_argument("--auc-min", type=float, default=0.55)
    parser.add_argument("--auc-drop-max", type=float, default=0.015)
    parser.add_argument("--min-test-rows", type=int, default=80)
    parser.add_argument("--train-filter-min-pct-change-60s", type=float, default=None)
    parser.add_argument("--train-filter-max-trade-imbalance", type=float, default=None)
    parser.add_argument("--train-filter-min-pa", type=float, default=None)
    parser.add_argument(
        "--shadow-dataset",
        type=str,
        default=None,
        help="shadow_trader_daemon이 수집한 CSV 경로. 지정 시 weak dataset에 병합",
    )
    parser.add_argument(
        "--shadow-weight",
        type=float,
        default=0.30,
        help="shadow dataset 샘플 가중치 (weak보다 높게: 실시간 고품질 데이터)",
    )
    parser.add_argument(
        "--use-torch",
        action="store_true",
        default=False,
        help="PyTorch MLP 모델 사용 (기본: RF)",
    )
    parser.add_argument(
        "--recommended-min-n",
        type=int,
        default=80,
        help="추천 threshold 성과 판단에 필요한 최소 샘플 수",
    )
    parser.add_argument(
        "--recommended-net-krw-min",
        type=float,
        default=0.0,
        help="추천 threshold의 최소 순손익(KRW)",
    )
    parser.add_argument(
        "--recommended-win-rate-min",
        type=float,
        default=20.0,
        help="추천 threshold의 최소 승률(%)",
    )
    parser.add_argument(
        "--insight-stop-loss-ratio-max",
        type=float,
        default=0.62,
        help="feature insight 상 허용 가능한 최대 stop_loss_ratio",
    )
    parser.add_argument(
        "--insight-avg-pnl-pct-min",
        type=float,
        default=0.0,
        help="feature insight 상 최소 avg_sum_exit_pnl_pct",
    )
    parser.add_argument(
        "--scenario-guard-ids",
        type=str,
        default="S5_OVERHEAT,S2_WIDE_SPREAD",
        help="보호 시나리오 CSV. 해당 시나리오 성능이 나쁘면 승격 거부",
    )
    parser.add_argument(
        "--scenario-guard-min-n",
        type=int,
        default=3,
        help="시나리오 가드 판단 최소 샘플 수",
    )
    parser.add_argument(
        "--scenario-guard-net-krw-min",
        type=float,
        default=0.0,
        help="시나리오 가드 최소 순손익(KRW)",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path("upbit_agent_v6/logs"),
    )
    args = parser.parse_args()

    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    args.log_dir.mkdir(parents=True, exist_ok=True)
    ds_real = args.log_dir / f"ml_entry_dataset_{ts}.csv"
    ds_weak = args.log_dir / f"ml_entry_weak_dataset_{ts}.csv"
    model = args.log_dir / f"ml_entry_model_{ts}.pkl"
    report = args.log_dir / f"ml_entry_model_report_{ts}.json"
    requested_profile_key = _normalize_trigger_key(args.allowed_triggers)
    pointer = args.log_dir / f"ml_entry_best_model_{requested_profile_key}.json"
    active_model = args.log_dir / f"ml_entry_model_{requested_profile_key}.pkl"
    active_report = args.log_dir / f"ml_entry_model_report_{requested_profile_key}.json"
    # Backward compatibility: pullback profile remains default runtime model path.
    legacy_active_model = args.log_dir / "ml_entry_model.pkl"
    legacy_active_report = args.log_dir / "ml_entry_model_report.json"

    _run([args.python_bin, "scripts/build_ml_dataset.py", "--out-csv", str(ds_real)])
    _run(
        [
            args.python_bin,
            "scripts/build_entry_weak_dataset.py",
            "--hours",
            str(args.hours),
            "--max-markets",
            str(args.max_markets),
            "--min-24h-value-krw",
            str(args.min_24h_value_krw),
            "--minutes-per-market",
            str(args.minutes_per_market),
            "--max-candidates-per-market",
            str(args.max_candidates_per_market),
            "--candidate-min-gap-sec",
            str(args.candidate_min_gap_sec),
            "--weak-sources",
            str(args.weak_sources),
            "--default-unknown-trigger",
            str(args.default_unknown_trigger),
            "--out-csv",
            str(ds_weak),
        ]
    )

    # Shadow dataset 병합: shadow_trader_daemon이 수집한 고품질 실시간 데이터
    shadow_csv_path = None
    if args.shadow_dataset:
        _sdp = Path(args.shadow_dataset)
    else:
        # 기본 경로: logs/shadow_entry_dataset.csv
        _sdp = args.log_dir / "shadow_entry_dataset.csv"
    if _sdp.exists():
        shadow_csv_path = _sdp
        print(f"[shadow] dataset 발견: {_sdp} ({_sdp.stat().st_size // 1024}KB)")
    else:
        print(f"[shadow] dataset 없음 ({_sdp}) → weak dataset만 사용")

    def _train_cmd(allowed_triggers: str) -> list[str]:
        # PyTorch 또는 RF 선택
        if getattr(args, "use_torch", False):
            train_script = "scripts/train_entry_model_torch.py"
            base_cmd = [
                args.python_bin, train_script,
                "--dataset", str(ds_real),
                "--test-ratio", str(args.test_ratio),
                "--out-model", str(model),
                "--out-report", str(report),
                "--min-coverage-pct", "8",
                "--min-threshold-count", "8",
                "--weak-weight", str(args.weak_weight),
                "--allowed-triggers", str(allowed_triggers),
                "--epochs", "200",
                "--device", "mps",
            ]
        else:
            train_script = "scripts/train_entry_model.py"
            base_cmd = [
                args.python_bin, train_script,
                "--dataset", str(ds_real),
                "--test-ratio", str(args.test_ratio),
                "--out-model", str(model),
                "--out-report", str(report),
                "--min-coverage-pct", "8",
                "--min-threshold-count", "8",
                "--weak-weight", str(args.weak_weight),
                "--allowed-triggers", str(allowed_triggers),
                "--model-kind", "rf",
            ]

        # weak dataset (기존)
        if ds_weak.exists():
            base_cmd += ["--extra-dataset", str(ds_weak)]

        # shadow dataset 병합 (우선순위: shadow > weak)
        # shadow는 실시간 고품질 데이터이므로 별도 extra-dataset2 파라미터로 추가
        # train_entry_model.py가 --extra-dataset2를 지원하지 않으므로
        # shadow + weak를 합쳐서 하나의 extra-dataset으로 전달
        if shadow_csv_path is not None and not getattr(args, "use_torch", False):
            # shadow와 weak를 합친 merged csv 생성
            merged_csv = args.log_dir / f"ml_entry_merged_weak_{ts}.csv"
            _merge_csvs([ds_weak, shadow_csv_path], merged_csv, shadow_weight=args.shadow_weight)
            base_cmd = [c if c != str(ds_weak) else str(merged_csv) for c in base_cmd]
            print(f"[shadow] merged weak+shadow → {merged_csv}")

        cmd = base_cmd
        if args.train_filter_min_pct_change_60s is not None:
            cmd += ["--filter-min-pct-change-60s", str(args.train_filter_min_pct_change_60s)]
        if args.train_filter_max_trade_imbalance is not None:
            cmd += ["--filter-max-trade-imbalance", str(args.train_filter_max_trade_imbalance)]
        if args.train_filter_min_pa is not None:
            cmd += ["--filter-min-pa", str(args.train_filter_min_pa)]
        return cmd

    train_allowed_triggers = str(args.allowed_triggers)
    fallback_used = False
    fallback_reason = ""
    fallback_triggers = str(args.fallback_allowed_triggers).strip()

    train_proc = _run_capture(_train_cmd(train_allowed_triggers))
    if train_proc.returncode != 0:
        msg = f"{train_proc.stdout or ''}\n{train_proc.stderr or ''}"
        if (
            "not enough labeled rows" in msg
            and train_allowed_triggers
            and fallback_triggers
            and fallback_triggers != train_allowed_triggers
        ):
            print(
                f"[warn] insufficient labels for triggers={train_allowed_triggers}; retry with {fallback_triggers}"
            )
            train_allowed_triggers = fallback_triggers
            fallback_used = True
            fallback_reason = "insufficient_labeled_rows"
            train_proc = _run_capture(_train_cmd(train_allowed_triggers))
        if train_proc.returncode != 0:
            raise subprocess.CalledProcessError(
                train_proc.returncode,
                _train_cmd(train_allowed_triggers),
                output=train_proc.stdout,
                stderr=train_proc.stderr,
            )

    new_rep = _read_json(report)
    new_auc = _safe_float(new_rep.get("auc_used"))
    test_rows = int(_safe_float(new_rep.get("test_rows")) or 0)
    recommended = new_rep.get("recommended") if isinstance(new_rep.get("recommended"), dict) else {}
    rec_n = int(_safe_float(recommended.get("n")) or 0)
    rec_net_krw = _safe_float(recommended.get("net_pnl_krw_sum"))
    rec_win_rate = _safe_float(recommended.get("win_rate_pct"))

    # If training succeeded but evaluation sample is too small, retry with broader triggers.
    if (
        test_rows < args.min_test_rows
        and train_allowed_triggers
        and fallback_triggers
        and fallback_triggers != train_allowed_triggers
    ):
        print(
            f"[warn] test_rows too low for triggers={train_allowed_triggers} "
            f"({test_rows}<{args.min_test_rows}); retry with {fallback_triggers}"
        )
        train_allowed_triggers = fallback_triggers
        fallback_used = True
        if not fallback_reason:
            fallback_reason = "low_test_rows"
        train_proc = _run_capture(_train_cmd(train_allowed_triggers))
        if train_proc.returncode != 0:
            raise subprocess.CalledProcessError(
                train_proc.returncode,
                _train_cmd(train_allowed_triggers),
                output=train_proc.stdout,
                stderr=train_proc.stderr,
            )
        new_rep = _read_json(report)
        new_auc = _safe_float(new_rep.get("auc_used"))
        test_rows = int(_safe_float(new_rep.get("test_rows")) or 0)
        recommended = new_rep.get("recommended") if isinstance(new_rep.get("recommended"), dict) else {}
        rec_n = int(_safe_float(recommended.get("n")) or 0)
        rec_net_krw = _safe_float(recommended.get("net_pnl_krw_sum"))
        rec_win_rate = _safe_float(recommended.get("win_rate_pct"))

    trained_profile_key = _normalize_trigger_key(train_allowed_triggers)
    pointer = args.log_dir / f"ml_entry_best_model_{trained_profile_key}.json"
    active_model = args.log_dir / f"ml_entry_model_{trained_profile_key}.pkl"
    active_report = args.log_dir / f"ml_entry_model_report_{trained_profile_key}.json"
    insight_report = args.log_dir / f"entry_feature_insights_{trained_profile_key}.json"

    # EV 중심 운영을 위해 학습 완료마다 feature band 인사이트를 생성한다.
    insight_proc = _run_capture(
        [
            args.python_bin,
            "scripts/report_entry_feature_insights.py",
            "--dataset",
            str(ds_real),
            "--allowed-triggers",
            str(train_allowed_triggers),
            "--bins",
            str(args.insight_bins),
            "--min-samples",
            str(args.insight_min_samples),
            "--out-json",
            str(insight_report),
        ]
    )
    if insight_proc.returncode != 0:
        print("[warn] feature insight report generation failed; continue without blocking promotion")
        insight_report = None
    insight_stop_loss_ratio: float | None = None
    insight_avg_sum_exit_pnl_pct: float | None = None
    if insight_report is not None and Path(insight_report).exists():
        insight_data = _read_json(Path(insight_report))
        insight_stop_loss_ratio = _safe_float(insight_data.get("stop_loss_ratio"))
        insight_avg_sum_exit_pnl_pct = _safe_float(insight_data.get("avg_sum_exit_pnl_pct"))

    scenario_guard_ids = [
        s.strip() for s in str(args.scenario_guard_ids).split(",") if s.strip()
    ]
    scenario_metrics = new_rep.get("scenario_metrics") if isinstance(new_rep.get("scenario_metrics"), list) else []
    scenario_bad: list[str] = []
    if scenario_guard_ids and scenario_metrics:
        by_id = {
            str(row.get("scenario_id")): row
            for row in scenario_metrics
            if isinstance(row, dict) and row.get("scenario_id") is not None
        }
        for sid in scenario_guard_ids:
            row = by_id.get(sid)
            if not row:
                continue
            n = int(_safe_float(row.get("n")) or 0)
            net = _safe_float(row.get("net_pnl_krw_sum"))
            if n >= int(args.scenario_guard_min_n) and net is not None and net < float(args.scenario_guard_net_krw_min):
                scenario_bad.append(f"{sid}:n={n},net={net:.1f}")

    prev_auc = None
    if pointer.exists():
        prev = _read_json(pointer)
        prev_auc = _safe_float(prev.get("auc_used"))

    promote = True
    reason = "ok"
    if new_auc is None:
        promote = False
        reason = "new_auc_missing"
    elif new_auc < args.auc_min:
        promote = False
        reason = f"new_auc_below_min({new_auc:.4f}<{args.auc_min:.4f})"
    elif test_rows < args.min_test_rows:
        promote = False
        reason = f"test_rows_low({test_rows}<{args.min_test_rows})"
    elif rec_n < args.recommended_min_n:
        promote = False
        reason = f"recommended_n_low({rec_n}<{args.recommended_min_n})"
    elif rec_net_krw is None or rec_net_krw < args.recommended_net_krw_min:
        promote = False
        reason = (
            f"recommended_net_krw_low({rec_net_krw if rec_net_krw is not None else 'None'}"
            f"<{args.recommended_net_krw_min})"
        )
    elif rec_win_rate is not None and rec_win_rate < args.recommended_win_rate_min:
        promote = False
        reason = f"recommended_win_rate_low({rec_win_rate:.2f}<{args.recommended_win_rate_min:.2f})"
    elif (
        insight_stop_loss_ratio is not None
        and insight_stop_loss_ratio > args.insight_stop_loss_ratio_max
    ):
        promote = False
        reason = (
            "insight_stop_loss_ratio_high("
            f"{insight_stop_loss_ratio:.4f}>{args.insight_stop_loss_ratio_max:.4f})"
        )
    elif (
        insight_avg_sum_exit_pnl_pct is not None
        and insight_avg_sum_exit_pnl_pct < args.insight_avg_pnl_pct_min
    ):
        promote = False
        reason = (
            "insight_avg_pnl_pct_low("
            f"{insight_avg_sum_exit_pnl_pct:.4f}<{args.insight_avg_pnl_pct_min:.4f})"
        )
    elif scenario_bad:
        promote = False
        reason = "scenario_guard_fail(" + ";".join(scenario_bad) + ")"
    elif prev_auc is not None and new_auc < (prev_auc - args.auc_drop_max):
        promote = False
        reason = f"auc_drop_too_large({new_auc:.4f}<{prev_auc:.4f}-{args.auc_drop_max:.4f})"

    result = {
        "ts_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "real_dataset": str(ds_real),
        "weak_dataset": str(ds_weak),
        "requested_profile_key": requested_profile_key,
        "trained_profile_key": trained_profile_key,
        "candidate_model": str(model),
        "candidate_report": str(report),
        "feature_insight_report": (str(insight_report) if insight_report is not None else None),
        "auc_used": new_auc,
        "test_rows": test_rows,
        "prev_auc_used": prev_auc,
        "train_allowed_triggers": train_allowed_triggers,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason or None,
        "recommended_n": rec_n,
        "recommended_net_pnl_krw_sum": rec_net_krw,
        "recommended_win_rate_pct": rec_win_rate,
        "insight_stop_loss_ratio": insight_stop_loss_ratio,
        "insight_avg_sum_exit_pnl_pct": insight_avg_sum_exit_pnl_pct,
        "scenario_guard_bad": scenario_bad,
        "promoted": promote,
        "reason": reason,
        "active_model": str(active_model),
        "active_report": str(active_report),
    }

    if promote:
        _promote(model, active_model)
        _promote(report, active_report)
        if trained_profile_key == "pullback":
            _promote(model, legacy_active_model)
            _promote(report, legacy_active_report)
        with pointer.open("w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=True, indent=2)
        print(f"[promoted] auc={new_auc:.4f} test_rows={test_rows}")

        # ── 모델 승격 후 자동 파라미터 튜닝 ─────────────────────────────────
        insights_path = args.log_dir / "entry_feature_insights_pullback.json"
        auto_tuner = PROJECT_ROOT / "scripts" / "auto_param_tuner.py"
        if auto_tuner.exists() and insights_path.exists():
            print("[auto_param_tuner] 모델 승격 후 파라미터 자동 조정 실행...")
            tuner_cmd = [
                args.python_bin,
                str(auto_tuner),
                "--insights", str(insights_path),
                "--report", str(active_report),
                "--sh", str(PROJECT_ROOT / "scripts" / "run_balanced.sh"),
                "--out-params", str(args.log_dir / "auto_params.json"),
                "--history", str(args.log_dir / "auto_params_history.json"),
                "--min-overall-n", "25",
            ]
            try:
                subprocess.run(tuner_cmd, check=True, env=_subprocess_env())
                print("[auto_param_tuner] 완료 ✅")
            except subprocess.CalledProcessError as e:
                print(f"[auto_param_tuner] 실패 (무시): {e}")
        else:
            print("[auto_param_tuner] insights 또는 tuner 스크립트 없음 → 스킵")
    else:
        fail_path = args.log_dir / f"ml_entry_candidate_rejected_{ts}.json"
        with fail_path.open("w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=True, indent=2)
        print(f"[rejected] {reason}")
        print(f"[saved] {fail_path}")


if __name__ == "__main__":
    main()
