#!/usr/bin/env python3
"""Trace pullback decisions: phase distribution + skip reason detail."""
import json
import time
from collections import Counter, defaultdict

NOW = int(time.time())
WINDOWS = {
    "1h": NOW - 3600,
    "6h": NOW - 21600,
}

# 각 윈도우별로 풀백 관련 status 추적
out = {k: {"skip_reasons": Counter(), "phases": Counter(), "depth_tiers": Counter()} for k in WINDOWS}

# market별 마지막 skip 데이터 (sample)
market_last = {}

with open("upbit_agent_v6/logs/decisions.jsonl") as f:
    for line in f:
        try:
            d = json.loads(line)
            ts = d.get("ts", 0)
            if d.get("status") != "skip":
                continue
            reason = d.get("reason", "?")
            tier = d.get("pullback_depth_tier", "?")
            for win, since in WINDOWS.items():
                if ts < since:
                    continue
                out[win]["skip_reasons"][reason] += 1
                out[win]["depth_tiers"][tier] += 1
            market = d.get("market", "?")
            market_last[market] = d
        except Exception:
            pass

for win in ["1h", "6h"]:
    print(f"\n=== Window: {win} ===")
    print(f"  skip events total: {sum(out[win]['skip_reasons'].values())}")
    print(f"  skip reasons:")
    for k, v in out[win]["skip_reasons"].most_common(10):
        print(f"    {v:7d}  {k}")
    print(f"  depth_tier 분포:")
    for k, v in out[win]["depth_tiers"].most_common(10):
        print(f"    {v:7d}  {k}")

print("\n=== 활성 풀백 마켓 마지막 skip 샘플 (mid/shallow/deep 우선) ===")
high_tier_markets = [(m, d) for m, d in market_last.items()
                      if d.get("pullback_depth_tier") in ("mid", "shallow", "deep")]
for m, d in high_tier_markets[:8]:
    print(f"\n  market={m}")
    print(f"    reason={d.get('reason')}")
    print(f"    tier={d.get('pullback_depth_tier')}")
    print(f"    depth_pct={d.get('pullback_depth_pct')}")
    print(f"    tier_escalating={d.get('tier_escalating')}")
    print(f"    coin_profile={d.get('coin_profile')}")
    print(f"    atr_band={d.get('atr_band')}")
