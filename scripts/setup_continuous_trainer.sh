#!/usr/bin/env bash
# 24h 연속학습 데몬 설치 스크립트
# 사용: bash scripts/setup_continuous_trainer.sh [install|uninstall|status|test]

set -euo pipefail

LABEL="com.risktaking.continuous-trainer"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
PYTHON="/opt/homebrew/Caskroom/miniconda/base/envs/Investment_agent/bin/python"
WORKDIR="/Users/kimminkyu/Desktop/MAIN/AGENT/Risk_Taking_agent_Upbit_ver1"
LOG_OUT="/tmp/${LABEL}.out.log"
LOG_ERR="/tmp/${LABEL}.err.log"

ACTION="${1:-install}"

case "$ACTION" in
install)
    echo "[연속학습 데몬 설치]"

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
    <string>scripts/continuous_trainer_daemon.py</string>
    <string>--watch-interval</string>
    <string>1800</string>
    <string>--min-new-trades</string>
    <string>8</string>
    <string>--max-retrain-interval</string>
    <string>14400</string>
    <string>--min-new-trades-fallback</string>
    <string>3</string>
    <string>--min-shadow-samples</string>
    <string>2</string>
    <string>--shadow-weight</string>
    <string>0.40</string>
    <string>--epochs</string>
    <string>150</string>
    <string>--lr</string>
    <string>0.0003</string>
    <string>--hidden-dim</string>
    <string>64</string>
    <string>--n-residual</string>
    <string>3</string>
    <string>--dropout</string>
    <string>0.35</string>
    <string>--weak-weight</string>
    <string>0.10</string>
    <string>--filter-min-pct60</string>
    <string>0.0040</string>
    <string>--filter-max-imb</string>
    <string>36.0</string>
    <string>--ewc-lambda</string>
    <string>400.0</string>
    <string>--min-auc</string>
    <string>0.52</string>
    <string>--min-net-pnl</string>
    <string>0.0</string>
    <string>--min-win-rate</string>
    <string>0.22</string>
    <string>--min-rec-samples</string>
    <string>5</string>
    <string>--min-threshold-count</string>
    <string>5</string>
    <string>--device</string>
    <string>mps</string>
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

    echo "plist 생성: $PLIST"
    launchctl load "$PLIST"
    echo "데몬 로드 완료"
    echo ""
    echo "상태 확인: bash scripts/setup_continuous_trainer.sh status"
    echo "로그 확인: tail -f $LOG_OUT"
    ;;

uninstall)
    echo "[연속학습 데몬 제거]"
    launchctl unload "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
    echo "제거 완료"
    ;;

status)
    echo "[데몬 상태]"
    launchctl print "gui/$(id -u)/${LABEL}" 2>/dev/null || echo "실행 중 아님"
    echo ""
    echo "--- 최근 로그 (stdout) ---"
    tail -n 30 "$LOG_OUT" 2>/dev/null || echo "(로그 없음)"
    ;;

test)
    echo "[단발 테스트 실행]"
    "$PYTHON" scripts/continuous_trainer_daemon.py \
        --watch-interval 60 \
        --min-new-trades 1 \
        --epochs 30 \
        --device mps
    ;;

*)
    echo "사용법: $0 [install|uninstall|status|test]"
    exit 1
    ;;
esac
