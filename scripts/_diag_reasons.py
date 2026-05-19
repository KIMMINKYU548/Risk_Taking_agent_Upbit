#!/usr/bin/env python3
"""Analyze recent decision reasons by time window."""
import json
import sys
import time
from collections import Counter

NOW = int(time.time())
WINDOWS = {
    "1h": NOW - 3600,
    "6h": NOW - 21600,
    "12h": NOW - 43200,
    "24h": NOW - 86400,
}

stats = {k: {"loops": 0, "armed_max": 0, "pa_loops": 0, "cnt": Counter()} for k in WINDOWS}

with open("upbit_agent_v6/logs/decisions.jsonl") as f:
    for line in f:
        try:
            d = json.loads(line)
            ts = d.get("ts", 0)
            if d.get("status") != "scan_summary":
                continue
            armed = d.get("armed", 0) or 0
            pa = d.get("pullback_active", 0) or 0
            r = d.get("reasons_top5") or []
            for win, since in WINDOWS.items():
                if ts < since:
                    continue
                s = stats[win]
                s["loops"] += 1
                if armed > s["armed_max"]:
                    s["armed_max"] = armed
                if pa > 0:
                    s["pa_loops"] += 1
                for item in r:
                    s["cnt"][item["reason"]] += item["count"]
        except Exception:
            pass

for win in ["1h", "6h", "12h", "24h"]:
    s = stats[win]
    print(f"\n=== Window: {win} ===")
    print(f"  scan_summary loops: {s['loops']:6d}")
    print(f"  armed_max         : {s['armed_max']}")
    print(f"  pullback_active>0 : {s['pa_loops']} loops")
    print(f"  top reasons:")
    total = sum(s["cnt"].values()) or 1
    for k, v in s["cnt"].most_common(15):
        pct = v * 100.0 / total
        print(f"    {v:7d}  ({pct:5.1f}%)  {k}")
