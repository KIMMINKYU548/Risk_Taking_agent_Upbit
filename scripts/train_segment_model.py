from __future__ import annotations

import argparse
import csv
import json
import pickle
from pathlib import Path

try:
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import accuracy_score, roc_auc_score
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler
except Exception as err:  # pragma: no cover
    raise SystemExit(
        "missing ML dependencies (numpy/scikit-learn). "
        "Install requirements in your conda env first. "
        f"detail={err}"
    )


FEATURES = [
    "ret_1m",
    "ret_5m",
    "ret_15m",
    "ret_30m",
    "ret_60m",
    "range_30m",
    "range_60m",
    "mdd_30m",
    "mdd_60m",
    "vol_z_30m",
    "hour_kst",
]


def _to_float(v: str | None) -> float | None:
    try:
        if v in (None, "", "None"):
            return None
        x = float(v)
        if np.isfinite(x):
            return x
    except Exception:
        return None
    return None


def _to_int(v: str | None) -> int | None:
    x = _to_float(v)
    if x is None:
        return None
    return int(x)


def main() -> None:
    parser = argparse.ArgumentParser(description="Train baseline segment model from feature store")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("upbit_agent_v6/logs/segment_feature_store.csv"),
    )
    parser.add_argument(
        "--label-col",
        type=str,
        default="label_choppy_uptrend_60m",
        choices=("label_uptrend_30m", "label_uptrend_60m", "label_choppy_uptrend_60m"),
    )
    parser.add_argument("--test-ratio", type=float, default=0.2)
    parser.add_argument(
        "--out-model",
        type=Path,
        default=Path("upbit_agent_v6/logs/segment_model.pkl"),
    )
    parser.add_argument(
        "--out-report",
        type=Path,
        default=Path("upbit_agent_v6/logs/segment_model_report.json"),
    )
    args = parser.parse_args()

    if not args.dataset.exists():
        raise SystemExit(f"dataset not found: {args.dataset}")

    rows: list[tuple[float, list[float], int]] = []
    with args.dataset.open("r", encoding="utf-8") as f:
        r = csv.DictReader(f)
        for row in r:
            ts = _to_float(row.get("ts"))
            y = _to_int(row.get(args.label_col))
            if ts is None or y is None:
                continue
            feat: list[float] = []
            valid = True
            for k in FEATURES:
                v = _to_float(row.get(k))
                if v is None:
                    valid = False
                    break
                feat.append(v)
            if not valid:
                continue
            rows.append((ts, feat, y))

    if len(rows) < 500:
        raise SystemExit(f"not enough rows for segment model: {len(rows)} (need >= 500)")

    rows.sort(key=lambda x: x[0])  # time-based split
    split_idx = int(len(rows) * (1.0 - max(0.05, min(0.5, args.test_ratio))))
    if split_idx <= 0 or split_idx >= len(rows):
        raise SystemExit("invalid split index")

    train = rows[:split_idx]
    test = rows[split_idx:]
    X_train = np.array([x[1] for x in train], dtype=float)
    y_train = np.array([x[2] for x in train], dtype=int)
    X_test = np.array([x[1] for x in test], dtype=float)
    y_test = np.array([x[2] for x in test], dtype=int)

    clf = Pipeline(
        steps=[
            ("scaler", StandardScaler()),
            ("lr", LogisticRegression(max_iter=400, class_weight="balanced")),
        ]
    )
    clf.fit(X_train, y_train)

    pred = clf.predict(X_test)
    prob = clf.predict_proba(X_test)[:, 1]
    acc = accuracy_score(y_test, pred)
    try:
        auc = roc_auc_score(y_test, prob)
    except ValueError:
        auc = float("nan")

    print("=== Segment Baseline Model ===")
    print(f"label={args.label_col} rows={len(rows)} train={len(train)} test={len(test)}")
    print(f"accuracy={acc:.4f} auc={auc:.4f}")

    thresholds = []
    for th in [0.5, 0.6, 0.7, 0.8]:
        idx = [i for i, p in enumerate(prob) if p >= th]
        if not idx:
            print(f"threshold>={th:.1f}: n=0")
            thresholds.append(
                {
                    "threshold": th,
                    "n": 0,
                    "coverage_pct": 0.0,
                    "positive_rate_pct": None,
                }
            )
            continue
        pos_rate = 100.0 * float(np.mean([y_test[i] for i in idx]))
        coverage = 100.0 * len(idx) / len(y_test)
        print(
            "threshold>={:.1f}: n={} coverage={:.1f}% positive_rate={:.1f}%".format(
                th, len(idx), coverage, pos_rate
            )
        )
        thresholds.append(
            {
                "threshold": th,
                "n": len(idx),
                "coverage_pct": coverage,
                "positive_rate_pct": pos_rate,
            }
        )

    lr = clf.named_steps["lr"]
    coef = lr.coef_[0]
    top_idx = np.argsort(np.abs(coef))[::-1][:8]
    top_features = [
        {"feature": FEATURES[i], "coef": float(coef[i])}
        for i in top_idx
    ]
    print("top_features=", top_features)

    report = {
        "label_col": args.label_col,
        "rows": len(rows),
        "train_rows": len(train),
        "test_rows": len(test),
        "accuracy": float(acc),
        "auc": None if np.isnan(auc) else float(auc),
        "thresholds": thresholds,
        "top_features": top_features,
        "features": FEATURES,
    }
    args.out_report.parent.mkdir(parents=True, exist_ok=True)
    with args.out_report.open("w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=True, indent=2)
    print(f"saved_report={args.out_report}")

    payload = {
        "model": clf,
        "features": FEATURES,
        "label_col": args.label_col,
    }
    args.out_model.parent.mkdir(parents=True, exist_ok=True)
    with args.out_model.open("wb") as f:
        pickle.dump(payload, f)
    print(f"saved_model={args.out_model}")


if __name__ == "__main__":
    main()
