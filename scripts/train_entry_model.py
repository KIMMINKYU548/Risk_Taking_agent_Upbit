from __future__ import annotations

import argparse
import csv
import json
import pickle
import math
from pathlib import Path
from typing import Any

try:
    import numpy as np
    from sklearn.feature_extraction import DictVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import accuracy_score, roc_auc_score
    from sklearn.ensemble import RandomForestClassifier
except Exception as err:  # pragma: no cover - runtime dependency guard
    raise SystemExit(
        "missing ML dependencies (numpy/scikit-learn). "
        "Install requirements in your runtime env first. "
        f"detail={err}"
    )


def _to_float(v: str | None) -> float | None:
    try:
        if v in (None, "", "None"):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_int(v: str | None) -> int | None:
    f = _to_float(v)
    if f is None:
        return None
    return int(f)


def _top_feature_importance(
    model: Any, vec: DictVectorizer, top_n: int = 15
) -> list[dict[str, float]]:
    names = list(vec.get_feature_names_out())
    vals: list[float] | None = None
    if hasattr(model, "feature_importances_"):
        try:
            vals = [float(x) for x in model.feature_importances_]
        except Exception:
            vals = None
    elif hasattr(model, "coef_"):
        try:
            coef = np.asarray(model.coef_, dtype=float)
            if coef.ndim == 2 and coef.shape[0] >= 1:
                vals = [float(abs(x)) for x in coef[0]]
        except Exception:
            vals = None
    if not vals:
        return []
    rows = [{"feature": n, "importance": float(v)} for n, v in zip(names, vals)]
    rows.sort(key=lambda x: x["importance"], reverse=True)
    return rows[: max(1, int(top_n))]


def main() -> None:
    parser = argparse.ArgumentParser(description="Train baseline entry quality model")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("upbit_agent_v6/logs/ml_entry_dataset.csv"),
    )
    parser.add_argument("--test-ratio", type=float, default=0.2)
    parser.add_argument(
        "--out-model",
        type=Path,
        default=Path("upbit_agent_v6/logs/ml_entry_model.pkl"),
    )
    parser.add_argument(
        "--out-report",
        type=Path,
        default=Path("upbit_agent_v6/logs/ml_entry_model_report.json"),
    )
    parser.add_argument(
        "--extra-dataset",
        type=Path,
        default=None,
        help="추가 학습 데이터셋 CSV(weak label 등)를 합쳐 학습",
    )
    parser.add_argument(
        "--label-col",
        type=str,
        default="label_win",
        help="학습 라벨 컬럼명 (기본 label_win)",
    )
    parser.add_argument(
        "--min-coverage-pct",
        type=float,
        default=8.0,
        help="threshold 추천 시 최소 커버리지(%%)",
    )
    parser.add_argument(
        "--min-threshold-count",
        type=int,
        default=8,
        help="threshold 추천 시 최소 샘플 수",
    )
    parser.add_argument(
        "--weak-weight",
        type=float,
        default=0.25,
        help="약지도(extra-dataset) 샘플 가중치 배수",
    )
    parser.add_argument(
        "--real-weight",
        type=float,
        default=1.0,
        help="실체결(dataset) 샘플 가중치 배수",
    )
    parser.add_argument(
        "--model-kind",
        type=str,
        default="auto",
        choices=["auto", "logistic", "rf"],
        help="학습 모델 종류(auto=로지스틱/RF 중 AUC 우수 모델 선택)",
    )
    parser.add_argument(
        "--allowed-triggers",
        type=str,
        default="",
        help="학습에 포함할 entry_trigger CSV (예: pullback,breakout). 비우면 전체",
    )
    parser.add_argument("--filter-min-pct-change-60s", type=float, default=None, help="이 값 미만 pct_change_60s 샘플 제외")
    parser.add_argument("--filter-max-trade-imbalance", type=float, default=None, help="이 값 초과 trade_imbalance 샘플 제외")
    parser.add_argument("--filter-min-pa", type=float, default=None, help="이 값 미만 pa 샘플 제외")
    parser.add_argument("--apply-filters-to-weak", action="store_true", help="weak(extra-dataset)에도 EV 필터 적용")
    args = parser.parse_args()

    if not args.dataset.exists():
        raise SystemExit(f"dataset not found: {args.dataset}")
    allowed_triggers = {
        t.strip() for t in str(args.allowed_triggers).split(",") if t.strip()
    }

    def _append_rows_from_csv(
        path: Path,
        out_rows: list[tuple[dict[str, float], int, float]],
        source_weight: float,
        apply_ev_filter: bool,
    ) -> None:
        with path.open("r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                trig = str(row.get("entry_trigger", "unknown"))
                if allowed_triggers and trig not in allowed_triggers:
                    continue
                label = _to_int(row.get(args.label_col))
                if label is None:
                    continue

                # Optional EV-oriented sample filters (typically real-data only)
                if apply_ev_filter:
                    row_pct60 = _to_float(row.get("pct_change_60s"))
                    row_imb = _to_float(row.get("trade_imbalance"))
                    row_pa = _to_float(row.get("pa"))
                    if args.filter_min_pct_change_60s is not None:
                        if row_pct60 is None or row_pct60 < float(args.filter_min_pct_change_60s):
                            continue
                    if args.filter_max_trade_imbalance is not None:
                        if row_imb is None or row_imb > float(args.filter_max_trade_imbalance):
                            continue
                    if args.filter_min_pa is not None:
                        if row_pa is None or row_pa < float(args.filter_min_pa):
                            continue
                feat = {
                    "rvi": _to_float(row.get("rvi")) or 0.0,
                    "pa": _to_float(row.get("pa")) or 0.0,
                    "obp": _to_float(row.get("obp")) or 0.0,
                    "best_share": _to_float(row.get("best_share")) or 0.0,
                    "spread_pct": _to_float(row.get("spread_pct")) or 0.0,
                    "pullback_ratio": _to_float(row.get("pullback_ratio")) or 0.0,
                    "chase_pct": _to_float(row.get("chase_pct")) or 0.0,
                    "confirm_rvi_required": _to_float(row.get("confirm_rvi_required")) or 0.0,
                    "pct_change_60s": _to_float(row.get("pct_change_60s")) or 0.0,
                    "trade_imbalance": _to_float(row.get("trade_imbalance")) or 0.0,
                    "trade_imbalance_raw": _to_float(row.get("trade_imbalance_raw")) or 0.0,
                    "entry_hour_kst": _to_float(row.get("entry_hour_kst")) or 0.0,
                    "confirm_cond_breakout": _to_float(row.get("confirm_cond_breakout")) or 0.0,
                    "confirm_cond_rvi": _to_float(row.get("confirm_cond_rvi")) or 0.0,
                    "confirm_cond_obp": _to_float(row.get("confirm_cond_obp")) or 0.0,
                    "confirm_cond_pct": _to_float(row.get("confirm_cond_pct")) or 0.0,
                    "minutes_since_last_entry_market": (
                        _to_float(row.get("minutes_since_last_entry_market")) or 0.0
                    ),
                    "near_spike_age_sec": _to_float(row.get("near_spike_age_sec")) or 0.0,
                    "pre_skip_120s": _to_float(row.get("pre_skip_120s")) or 0.0,
                    "pre_skip_rvi_low_120s": _to_float(row.get("pre_skip_rvi_low_120s")) or 0.0,
                    "pre_skip_spread_high_120s": _to_float(row.get("pre_skip_spread_high_120s")) or 0.0,
                    "pre_skip_trade_imbalance_low_120s": (
                        _to_float(row.get("pre_skip_trade_imbalance_low_120s")) or 0.0
                    ),
                    "pre_skip_pullback_imbalance_low_120s": (
                        _to_float(row.get("pre_skip_pullback_imbalance_low_120s")) or 0.0
                    ),
                    "intra_rvi": _to_float(row.get("intra_rvi")) or 0.0,
                    "intra_rvi_projected": _to_float(row.get("intra_rvi_projected")) or 0.0,
                    "rvi_ladder_stage": _to_float(row.get("rvi_ladder_stage")) or 0.0,
                    "rvi_ladder_prev_mult": _to_float(row.get("rvi_ladder_prev_mult")) or 0.0,
                    "rvi_ladder_required_mult": _to_float(row.get("rvi_ladder_required_mult")) or 0.0,
                    "rvi_ladder_pass": _to_float(row.get("rvi_ladder_pass")) or 0.0,
                    "rvi_ladder_triggered": _to_float(row.get("rvi_ladder_triggered")) or 0.0,
                    # label_trades.py 출력 특징 — 보유 시간, 실손익 (학습 참고용)
                    "held_sec": max(0.0, _to_float(row.get("held_sec")) or 0.0),
                    "held_min": max(0.0, (_to_float(row.get("held_sec")) or 0.0) / 60.0),
                    "label_net_pnl_krw": _to_float(row.get("label_net_pnl_krw")) or 0.0,
                    "scenario_id=" + str(row.get("scenario_id", "S0_BASE")): 1.0,
                    "entry_trigger=" + str(row.get("entry_trigger", "unknown")): 1.0,
                    "zone=" + str(row.get("zone", "NONE")): 1.0,
                    "input_state=" + str(row.get("input_state", "unknown")): 1.0,
                    "__label_net_pnl_krw": _to_float(row.get("label_net_pnl_krw")),
                    "__label_sum_exit_pnl_pct": _to_float(row.get("label_sum_exit_pnl_pct")),
                }
                hour = feat["entry_hour_kst"]
                feat["hour_sin"] = math.sin((hour % 24.0) / 24.0 * 2.0 * math.pi)
                feat["hour_cos"] = math.cos((hour % 24.0) / 24.0 * 2.0 * math.pi)
                feat["rvi_x_obp"] = feat["rvi"] * feat["obp"]
                feat["pa_x_obp"] = feat["pa"] * feat["obp"]
                feat["spread_x_chase"] = feat["spread_pct"] * feat["chase_pct"]
                feat["imbalance_abs_diff_1"] = abs(feat["trade_imbalance"] - 1.0)
                out_rows.append((feat, label, max(0.01, float(source_weight))))

    rows: list[tuple[dict[str, float], int, float]] = []
    _append_rows_from_csv(args.dataset, rows, source_weight=float(args.real_weight), apply_ev_filter=True)
    if args.extra_dataset is not None and args.extra_dataset.exists():
        _append_rows_from_csv(args.extra_dataset, rows, source_weight=float(args.weak_weight), apply_ev_filter=bool(args.apply_filters_to_weak))
        print(f"extra_dataset_loaded={args.extra_dataset}")

    if len(rows) < 25:
        raise SystemExit(f"not enough labeled rows: {len(rows)} (need >= 25)")

    # Randomized split avoids deterministic tail-bias when real/weak datasets are concatenated.
    test_ratio = max(0.05, min(0.5, float(args.test_ratio)))
    idx = np.arange(len(rows))
    rng = np.random.default_rng(42)
    rng.shuffle(idx)
    split_idx = int(len(rows) * (1.0 - test_ratio))
    if split_idx <= 0 or split_idx >= len(rows):
        raise SystemExit("invalid split")
    train_rows = [rows[i] for i in idx[:split_idx]]
    test_rows = [rows[i] for i in idx[split_idx:]]
    X_train_raw = [{k: v for k, v in f.items() if not k.startswith("__")} for f, _, _ in train_rows]
    X_test_raw = [{k: v for k, v in f.items() if not k.startswith("__")} for f, _, _ in test_rows]
    y_train = np.array([y for _, y, _ in train_rows], dtype=int)
    y_test = np.array([y for _, y, _ in test_rows], dtype=int)
    train_pnl = [_to_float(f.get("__label_sum_exit_pnl_pct")) for f, _, _ in train_rows]
    source_w = np.array([w for _, _, w in train_rows], dtype=float)
    sample_weight = np.array(
        [
            1.0 + min(5.0, abs(v) * 30.0) if v is not None else 1.0
            for v in train_pnl
        ],
        dtype=float,
    )
    sample_weight = sample_weight * source_w

    vec = DictVectorizer(sparse=False)
    X_train = vec.fit_transform(X_train_raw)
    X_test = vec.transform(X_test_raw)
    candidates: list[tuple[str, Any]] = []
    if args.model_kind in ("auto", "logistic"):
        candidates.append(
            (
                "logistic",
                LogisticRegression(max_iter=400, class_weight="balanced"),
            )
        )
    if args.model_kind in ("auto", "rf"):
        candidates.append(
            (
                "rf",
                RandomForestClassifier(
                    n_estimators=300,
                    max_depth=10,
                    min_samples_leaf=12,
                    class_weight="balanced_subsample",
                    random_state=42,
                    n_jobs=-1,
                ),
            )
        )

    best_name = ""
    best_model = None
    best_prob_raw = None
    best_pred = None
    best_auc = float("-inf")
    for name, mdl in candidates:
        mdl.fit(X_train, y_train, sample_weight=sample_weight)
        pred_i = mdl.predict(X_test)
        prob_i = mdl.predict_proba(X_test)[:, 1]
        try:
            auc_i = roc_auc_score(y_test, prob_i)
        except ValueError:
            auc_i = float("nan")
        if not np.isnan(auc_i) and auc_i > best_auc:
            best_auc = float(auc_i)
            best_name = name
            best_model = mdl
            best_prob_raw = prob_i
            best_pred = pred_i

    if best_model is None or best_prob_raw is None or best_pred is None:
        raise SystemExit("failed to train candidate models")

    model = best_model
    pred = best_pred
    prob_raw = best_prob_raw
    acc = accuracy_score(y_test, pred)
    auc_raw = best_auc

    # If AUC < 0.5, invert score direction to use it as a quality gate.
    invert_score = False
    prob = prob_raw.copy()
    auc = auc_raw
    if not np.isnan(auc_raw) and auc_raw < 0.5:
        invert_score = True
        prob = 1.0 - prob_raw
        try:
            auc = roc_auc_score(y_test, prob)
        except ValueError:
            auc = float("nan")

    print("=== Baseline Entry Model ===")
    print(f"rows={len(rows)} train={len(X_train)} test={len(X_test)}")
    print(
        f"model={best_name} accuracy={acc:.4f} auc_raw={auc_raw:.4f} auc_used={auc:.4f} invert={invert_score}"
    )

    net_test = [_to_float(f.get("__label_net_pnl_krw")) for f, _, _ in test_rows]
    pnl_sum_test = [_to_float(f.get("__label_sum_exit_pnl_pct")) for f, _, _ in test_rows]
    threshold_rows: list[dict[str, float | int | None]] = []
    fixed_thresholds = [0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75]
    quantile_thresholds = sorted(
        set(float(np.quantile(prob, q)) for q in [0.50, 0.60, 0.70, 0.80, 0.90])
    )
    for q in sorted(set(fixed_thresholds + quantile_thresholds)):
        idx = [i for i, p in enumerate(prob) if p >= q]
        if not idx:
            print(f"threshold>={q:.2f}: n=0")
            threshold_rows.append(
                {
                    "threshold": q,
                    "n": 0,
                    "coverage_pct": 0.0,
                    "win_rate_pct": None,
                    "net_pnl_krw_sum": None,
                    "sum_exit_pnl_pct": None,
                }
            )
            continue
        win_rate = 100.0 * float(np.mean([y_test[i] for i in idx]))
        net_vals = [net_test[i] for i in idx if net_test[i] is not None]
        net_sum = float(np.sum(net_vals)) if net_vals else float("nan")
        pnl_vals = [pnl_sum_test[i] for i in idx if pnl_sum_test[i] is not None]
        pnl_sum = float(np.sum(pnl_vals)) if pnl_vals else float("nan")
        coverage = 100.0 * len(idx) / len(y_test)
        print(
            "threshold>={:.2f}: n={} coverage={:.1f}% win_rate={:.1f}% net_pnl_krw_sum={:.1f} sum_exit_pnl_pct={:.3f}".format(
                q,
                len(idx),
                coverage,
                win_rate,
                net_sum,
                pnl_sum * 100.0 if not np.isnan(pnl_sum) else float("nan"),
            )
        )
        threshold_rows.append(
            {
                "threshold": q,
                "n": len(idx),
                "coverage_pct": coverage,
                "win_rate_pct": win_rate,
                "net_pnl_krw_sum": None if np.isnan(net_sum) else net_sum,
                "sum_exit_pnl_pct": None if np.isnan(pnl_sum) else (pnl_sum * 100.0),
            }
        )

    # recommend threshold under basic coverage constraint
    candidates = [
        r
        for r in threshold_rows
        if r["n"]
        and int(r["n"]) >= max(1, int(args.min_threshold_count))
        and (
            r["coverage_pct"] is not None
            and float(r["coverage_pct"]) >= max(0.0, float(args.min_coverage_pct))
        )
    ]
    best = None
    if candidates:
        # Prefer thresholds with positive realized KRW PnL when available.
        with_krw = [r for r in candidates if r["net_pnl_krw_sum"] is not None]
        positive_krw = [
            r
            for r in candidates
            if r["net_pnl_krw_sum"] is not None and float(r["net_pnl_krw_sum"]) > 0.0
        ]
        if positive_krw:
            pool = positive_krw
            best = max(
                pool,
                key=lambda r: (
                    float(r["net_pnl_krw_sum"] or -1e9),
                    -1e9 if r["sum_exit_pnl_pct"] is None else float(r["sum_exit_pnl_pct"]),
                    -1e9 if r["win_rate_pct"] is None else float(r["win_rate_pct"]),
                ),
            )
        elif with_krw:
            # If all KRW sums are non-positive, choose the least-negative KRW first.
            best = max(
                with_krw,
                key=lambda r: (
                    float(r["net_pnl_krw_sum"] or -1e9),
                    -1e9 if r["sum_exit_pnl_pct"] is None else float(r["sum_exit_pnl_pct"]),
                    -1e9 if r["win_rate_pct"] is None else float(r["win_rate_pct"]),
                ),
            )
        else:
            # fallback to pnl% / win-rate only when KRW labels are absent.
            pos_pnl = [
                r
                for r in candidates
                if r["sum_exit_pnl_pct"] is not None and float(r["sum_exit_pnl_pct"]) > 0
            ]
            pool = pos_pnl if pos_pnl else candidates
            best = max(
                pool,
                key=lambda r: (
                    -1e9 if r["sum_exit_pnl_pct"] is None else float(r["sum_exit_pnl_pct"]),
                    -1e9 if r["win_rate_pct"] is None else float(r["win_rate_pct"]),
                ),
            )
        print(
            "recommended_threshold={:.2f} coverage={:.1f}% n={} net_pnl_krw_sum={} sum_exit_pnl_pct={}".format(
                float(best["threshold"]),
                float(best["coverage_pct"]),
                int(best["n"]),
                best["net_pnl_krw_sum"],
                best["sum_exit_pnl_pct"],
            )
        )

    report = {
        "model_kind": best_name,
        "allowed_triggers": sorted(allowed_triggers) if allowed_triggers else [],
        "rows": len(rows),
        "train_rows": len(X_train),
        "test_rows": len(X_test),
        "accuracy": float(acc),
        "auc_raw": None if np.isnan(auc_raw) else float(auc_raw),
        "auc_used": None if np.isnan(auc) else float(auc),
        "invert_score": invert_score,
        "thresholds": threshold_rows,
        "recommended": best,
    }
    # Scenario-level score diagnostics to support scenario-specific policy tuning.
    scenario_rows: list[dict[str, float | int | None | str]] = []
    scenario_keys = sorted(
        {
            k.split("=", 1)[1]
            for feat in X_test_raw
            for k, v in feat.items()
            if k.startswith("scenario_id=") and float(v) > 0.0
        }
    )
    for sc in scenario_keys:
        idx = [i for i, feat in enumerate(X_test_raw) if feat.get(f"scenario_id={sc}", 0.0) > 0.0]
        if not idx:
            continue
        y_vals = [int(y_test[i]) for i in idx]
        net_vals = [net_test[i] for i in idx if net_test[i] is not None]
        pnl_vals = [pnl_sum_test[i] for i in idx if pnl_sum_test[i] is not None]
        p_mean = float(np.mean([prob[i] for i in idx])) if idx else 0.0
        scenario_rows.append(
            {
                "scenario_id": sc,
                "n": len(idx),
                "win_rate_pct": (100.0 * float(np.mean(y_vals))) if y_vals else None,
                "score_mean": p_mean,
                "net_pnl_krw_sum": float(np.sum(net_vals)) if net_vals else None,
                "sum_exit_pnl_pct": (100.0 * float(np.sum(pnl_vals))) if pnl_vals else None,
            }
        )
    report["scenario_metrics"] = sorted(
        scenario_rows, key=lambda r: int(r.get("n") or 0), reverse=True
    )
    args.out_report.parent.mkdir(parents=True, exist_ok=True)
    with args.out_report.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=True, indent=2)
    print(f"saved_report={args.out_report}")

    model_payload = {
        "vectorizer": vec,
        "model": model,
        "model_kind": best_name,
        "allowed_triggers": sorted(allowed_triggers) if allowed_triggers else [],
        "invert_score": invert_score,
        "recommended_threshold": (best["threshold"] if best else 0.5),
    }
    args.out_model.parent.mkdir(parents=True, exist_ok=True)
    with args.out_model.open("wb") as f:
        pickle.dump(model_payload, f)
    print(f"saved_model={args.out_model}")

    # Add feature importance after model save so report reflects deployed model.
    top_importance = _top_feature_importance(model, vec, top_n=20)
    if top_importance:
        report["top_feature_importance"] = top_importance
        with args.out_report.open("w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=True, indent=2)
        print("top_feature_importance:")
        for row in top_importance[:10]:
            print("  - {}: {:.6f}".format(row["feature"], row["importance"]))


if __name__ == "__main__":
    main()
