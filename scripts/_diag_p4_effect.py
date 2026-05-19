#!/usr/bin/env python3
"""P4 적용 후 10h 신호 분포 정밀 진단."""
import json
import time
from collections import Counter, defaultdict

NOW = int(time.time())
SINCE_3H = NOW - 10800
SINCE_10H = NOW - 36000

# decisions.jsonl: scan_summary + skip 이벤트 둘 다 분석
loops_3h = 0
loops_10h = 0
pa_max_3h = 0
pa_max_10h = 0
armed_max_3h = 0
armed_max_10h = 0
pa_sum_3h = 0
pa_sum_10h = 0
ready_loops_3h = 0
ready_loops_10h = 0

skip_3h = Counter()
skip_10h = Counter()
depth_tier_3h = Counter()
gv3_scores_pass = []  # v3 점수 도달한 신호의 점수 분포 (10h)
gv3_skip_score_low_examples = []  # golden_v3_score_low 차단된 신호 샘플
gv3_dim_a_at_skip = []

with open("upbit_agent_v6/logs/decisions.jsonl") as f:
    for line in f:
        try:
            d = json.loads(line)
            ts = d.get("ts", 0)
            stat = d.get("status", "")
            if stat == "scan_summary":
                pa = d.get("pullback_active", 0) or 0
                ready = d.get("pullback_ready", 0) or 0
                armed = d.get("armed", 0) or 0
                if ts >= SINCE_10H:
                    loops_10h += 1
                    pa_sum_10h += pa
                    if pa > pa_max_10h: pa_max_10h = pa
                    if armed > armed_max_10h: armed_max_10h = armed
                    if ready > 0: ready_loops_10h += 1
                if ts >= SINCE_3H:
                    loops_3h += 1
                    pa_sum_3h += pa
                    if pa > pa_max_3h: pa_max_3h = pa
                    if armed > armed_max_3h: armed_max_3h = armed
                    if ready > 0: ready_loops_3h += 1
            elif stat == "skip":
                reason = d.get("reason", "?")
                if ts >= SINCE_10H:
                    skip_10h[reason] += 1
                if ts >= SINCE_3H:
                    skip_3h[reason] += 1
                    depth_tier_3h[d.get("pullback_depth_tier", "?")] += 1
                if reason == "golden_v3_score_low":
                    gscore = d.get("gv3_total") or d.get("golden_score") or 0
                    dim_a = d.get("gv3_dim_a", 0)
                    tier = d.get("gv3_tier", "?")
                    threshold = d.get("gv3_threshold", "?")
                    dim_a_min = d.get("gv3_dim_a_min", "?")
                    if ts >= SINCE_10H:
                        gv3_skip_score_low_examples.append({
                            "market": d.get("market"),
                            "gv3_total": gscore, "dim_a": dim_a,
                            "tier": tier, "threshold": threshold, "dim_a_min": dim_a_min,
                        })
        except Exception:
            pass

print(f"=== 10h 윈도우 ({SINCE_10H} ~ {NOW}) ===")
print(f"  scan_summary loops: {loops_10h}")
if loops_10h > 0:
    print(f"  avg pullback_active : {pa_sum_10h/loops_10h:.2f}  (max={pa_max_10h})")
    print(f"  armed_max           : {armed_max_10h}")
    print(f"  pullback_ready>0 loops: {ready_loops_10h}  ({100*ready_loops_10h/loops_10h:.1f}%)")
print()
print(f"  skip events: {sum(skip_10h.values())}")
for k, v in skip_10h.most_common(15):
    pct = 100.0 * v / max(1, sum(skip_10h.values()))
    print(f"    {v:7d}  ({pct:5.1f}%)  {k}")

print()
print(f"=== 3h 윈도우 ===")
print(f"  scan_summary loops: {loops_3h}")
if loops_3h > 0:
    print(f"  avg pullback_active : {pa_sum_3h/loops_3h:.2f}  (max={pa_max_3h})")
    print(f"  armed_max           : {armed_max_3h}")
    print(f"  pullback_ready>0 loops: {ready_loops_3h}  ({100*ready_loops_3h/loops_3h:.1f}%)")
print()
print(f"  3h depth_tier 분포:")
for k, v in depth_tier_3h.most_common():
    print(f"    {v:6d}  {k}")

print()
print(f"=== golden_v3_score_low 차단 샘플 ({len(gv3_skip_score_low_examples)}건 / 10h) ===")
if gv3_skip_score_low_examples:
    scores = [e["gv3_total"] for e in gv3_skip_score_low_examples if e["gv3_total"]]
    dims_a = [e["dim_a"] for e in gv3_skip_score_low_examples if e["dim_a"]]
    tier_counter = Counter([e["tier"] for e in gv3_skip_score_low_examples])
    if scores:
        print(f"  gv3_total: avg={sum(scores)/len(scores):.1f}  min={min(scores):.1f}  max={max(scores):.1f}")
        # histogram
        bins = [0, 30, 40, 50, 55, 60, 65, 70, 75, 80, 100]
        hist = [0]*(len(bins)-1)
        for s in scores:
            for i in range(len(bins)-1):
                if bins[i] <= s < bins[i+1]:
                    hist[i] += 1
                    break
        print(f"  gv3_total histogram:")
        for i, h in enumerate(hist):
            bar = "#" * min(50, h)
            print(f"    [{bins[i]:3d} ~ {bins[i+1]:3d}) : {h:5d}  {bar}")
    if dims_a:
        print(f"  dim_a    : avg={sum(dims_a)/len(dims_a):.1f}  min={min(dims_a):.1f}  max={max(dims_a):.1f}")
    print(f"  tier 분포: {dict(tier_counter)}")
    print(f"\n  최근 샘플 5건:")
    for e in gv3_skip_score_low_examples[-5:]:
        print(f"    {e['market']:15s}  tier={e['tier']:8s}  gv3={e['gv3_total']:.1f}  threshold={e['threshold']}  dim_a={e['dim_a']:.1f}/{e['dim_a_min']}")
