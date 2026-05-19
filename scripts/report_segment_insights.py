from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
from statistics import median


NUMERIC_FEATURES = [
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
]


def _to_float(v: str | None) -> float | None:
    try:
        if v in (None, "", "None"):
            return None
        x = float(v)
        if math.isfinite(x):
            return x
    except Exception:
        return None
    return None


def _quantile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = int(max(0, min(len(s) - 1, round(q * (len(s) - 1)))))
    return s[idx]


def _mean(vals: list[float]) -> float | None:
    if not vals:
        return None
    return sum(vals) / len(vals)


def _std(vals: list[float], mean_v: float | None = None) -> float | None:
    if not vals:
        return None
    m = _mean(vals) if mean_v is None else mean_v
    if m is None:
        return None
    v = sum((x - m) ** 2 for x in vals) / len(vals)
    return math.sqrt(v)


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract feature insights for uptrend/choppy labels")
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
    parser.add_argument(
        "--out-json",
        type=Path,
        default=Path("upbit_agent_v6/logs/segment_feature_insights.json"),
    )
    args = parser.parse_args()

    if not args.dataset.exists():
        raise SystemExit(f"dataset not found: {args.dataset}")

    pos: dict[str, list[float]] = {k: [] for k in NUMERIC_FEATURES}
    neg: dict[str, list[float]] = {k: [] for k in NUMERIC_FEATURES}
    pos_n = 0
    neg_n = 0

    with args.dataset.open("r", encoding="utf-8") as f:
        r = csv.DictReader(f)
        for row in r:
            y = _to_float(row.get(args.label_col))
            if y is None:
                continue
            target = pos if int(y) == 1 else neg
            if int(y) == 1:
                pos_n += 1
            else:
                neg_n += 1
            for k in NUMERIC_FEATURES:
                v = _to_float(row.get(k))
                if v is not None:
                    target[k].append(v)

    if pos_n == 0 or neg_n == 0:
        raise SystemExit(f"insufficient class balance: pos={pos_n} neg={neg_n}")

    insights = []
    for k in NUMERIC_FEATURES:
        p = pos[k]
        n = neg[k]
        if len(p) < 50 or len(n) < 50:
            continue
        p_mean = _mean(p)
        n_mean = _mean(n)
        p_std = _std(p, p_mean)
        n_std = _std(n, n_mean)
        pooled = None
        if p_std is not None and n_std is not None:
            pooled = (p_std + n_std) / 2.0
        effect = None
        if pooled and pooled > 1e-12 and p_mean is not None and n_mean is not None:
            effect = (p_mean - n_mean) / pooled

        insights.append(
            {
                "feature": k,
                "pos_n": len(p),
                "neg_n": len(n),
                "pos_mean": p_mean,
                "neg_mean": n_mean,
                "pos_median": median(p),
                "neg_median": median(n),
                "effect_size": effect,
                "recommended_band_q25_q75": [_quantile(p, 0.25), _quantile(p, 0.75)],
            }
        )

    insights.sort(
        key=lambda x: abs(float(x["effect_size"])) if x.get("effect_size") is not None else 0.0,
        reverse=True,
    )
    top = insights[:8]

    payload = {
        "label_col": args.label_col,
        "pos_count": pos_n,
        "neg_count": neg_n,
        "top_insights": top,
        "all_insights_count": len(insights),
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    with args.out_json.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=True, indent=2)

    print(f"label={args.label_col} pos={pos_n} neg={neg_n}")
    print("top_features_by_effect_size")
    for row in top:
        print(
            "{} effect={:.4f} pos_med={:.6f} neg_med={:.6f} band={}".format(
                row["feature"],
                float(row["effect_size"] or 0.0),
                float(row["pos_median"]),
                float(row["neg_median"]),
                row["recommended_band_q25_q75"],
            )
        )
    print(f"saved={args.out_json}")


if __name__ == "__main__":
    main()
