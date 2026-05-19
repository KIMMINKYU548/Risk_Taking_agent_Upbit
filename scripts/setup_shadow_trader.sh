#!/usr/bin/env bash
# Shadow Trader 데몬 설치 스크립트
# 사용: bash scripts/setup_shadow_trader.sh [install|uninstall|status|test]

set -euo pipefail

LABEL="com.risktaking.shadow-trader"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
PYTHON="/opt/homebrew/Caskroom/miniconda/base/envs/Investment_agent/bin/python"
WORKDIR="/Users/kimminkyu/Desktop/MAIN/AGENT/Risk_Taking_agent_Upbit_ver1"
LOG_OUT="/tmp/${LABEL}.out.log"
LOG_ERR="/tmp/${LABEL}.err.log"

ACTION="${1:-install}"

case "$ACTION" in
install)
    echo "[Shadow Trader 데몬 설치]"
    cat > "$PLIST" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple Computer//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>

  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON}</string>
    <string>scripts/shadow_trader_daemon.py</string>
    <string>--max-markets</string>
    <string>80</string>
    <string>--min-24h-krw</string>
    <string>2000000000</string>
    <string>--spike-arm-rvi-min</string>
    <string>1.0</string>
    <string>--spike-arm-change-min-pct</string>
    <string>0.006</string>
    <string>--entry-rvi-min</string>
    <string>1.0</string>
    <string>--entry-pct-change-min</string>
    <string>0.0015</string>
    <string>--entry-imbalance-max</string>
    <string>50.0</string>
    <string>--pullback-spike-min-pct</string>
    <string>0.008</string>
    <string>--pullback-ready-ttl-sec</string>
    <string>10.0</string>
    <string>--pullback-min-ratio</string>
    <string>0.04</string>
    <string>--pullback-max-ratio</string>
    <string>0.65</string>
    <string>--pullback-entry-min-ratio</string>
    <string>0.04</string>
    <string>--pullback-entry-max-ratio</string>
    <string>0.60</string>
    <string>--tp-pct</string>
    <string>0.012</string>
    <string>--sl-pct</string>
    <string>0.015</string>
    <string>--max-hold-sec</string>
    <string>1800</string>
    <string>--entry-cooldown-sec</string>
    <string>60</string>
    <string>--max-total-positions</string>
    <string>200</string>
    <string>--market-refresh-interval</string>
    <string>3600</string>
    <string>--csv-flush-interval</string>
    <string>300</string>
    <string>--virtual-position-krw</string>
    <string>50000</string>
  </array>

  <key>WorkingDirectory</key>
  <string>${WORKDIR}</string>

  <key>StandardOutPath</key>
  <string>${LOG_OUT}</string>

  <key>StandardErrorPath</key>
  <string>${LOG_ERR}</string>

  <key>KeepAlive</key>
  <true/>

  <key>RunAtLoad</key>
  <true/>

  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/opt/homebrew/Caskroom/miniconda/base/envs/Investment_agent/bin:/usr/bin:/bin</string>
    <key>PYTHONPATH</key>
    <string>${WORKDIR}</string>
  </dict>
</dict>
</plist>
EOF

    launchctl load "$PLIST"
    echo "Shadow Trader 데몬 설치 완료"
    echo ""
    echo "상태 확인: bash scripts/setup_shadow_trader.sh status"
    echo "로그:     tail -f $LOG_OUT"
    echo "데이터:   ${WORKDIR}/upbit_agent_v6/logs/shadow_entry_dataset.csv"
    ;;

uninstall)
    launchctl unload "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Shadow Trader 제거 완료"
    ;;

status)
    echo "[Shadow Trader 상태]"
    launchctl print "gui/$(id -u)/${LABEL}" 2>/dev/null || echo "실행 중 아님"
    echo ""
    echo "--- 최근 로그 ---"
    tail -n 40 "$LOG_OUT" 2>/dev/null || echo "(로그 없음)"
    echo ""
    echo "--- 수집된 데이터 ---"
    CSV="${WORKDIR}/upbit_agent_v6/logs/shadow_entry_dataset.csv"
    if [ -f "$CSV" ]; then
        echo "총 샘플 수: $(wc -l < "$CSV") 행"
        echo "파일 크기: $(du -h "$CSV" | cut -f1)"
    else
        echo "아직 없음 (데몬 시작 후 진입 신호 대기 중)"
    fi
    ;;

test)
    echo "[30초 테스트 실행 (Ctrl+C로 중지)]"
    "$PYTHON" scripts/shadow_trader_daemon.py \
        --max-markets 20 \
        --min-24h-krw 5000000000 \
        --max-total-positions 10 \
        --entry-cooldown-sec 60 \
        --csv-flush-interval 30 \
        --market-refresh-interval 7200
    ;;

stats)
    JSONL="${WORKDIR}/upbit_agent_v6/logs/shadow_entry_dataset.jsonl"
    if [ ! -f "$JSONL" ]; then
        echo "데이터 없음"
        exit 0
    fi
    echo "=== Shadow Trader 통계 ==="
    conda run -n Investment_agent python3 - << 'PY'
import json, sys
from pathlib import Path
jsonl = Path("upbit_agent_v6/logs/shadow_entry_dataset.jsonl")
rows = [json.loads(l) for l in jsonl.open() if l.strip()]
total = len(rows)
wins = sum(1 for r in rows if r.get("label_win") == 1)
by_reason = {}
for r in rows:
    k = r.get("exit_reason","?")
    by_reason[k] = by_reason.get(k, 0) + 1
print(f"총 가상 거래: {total}")
print(f"승: {wins} ({wins/max(1,total)*100:.1f}%)")
print(f"패: {total-wins} ({(total-wins)/max(1,total)*100:.1f}%)")
print(f"청산 이유: {by_reason}")
if rows:
    avg_pnl = sum(float(r.get("label_sum_exit_pnl_pct",0)) for r in rows) / total
    print(f"평균 PnL%: {avg_pnl:.4f}%")
PY
    ;;

*)
    echo "사용법: $0 [install|uninstall|status|test|stats]"
    ;;
esac
