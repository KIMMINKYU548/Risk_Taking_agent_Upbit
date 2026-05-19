#!/usr/bin/env zsh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.risktaking.entry-retrain.daily"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
PY_BIN="$(command -v python || true)"
if [[ -z "$PY_BIN" ]]; then
  PY_BIN="$(command -v python3 || true)"
fi
if [[ -z "$PY_BIN" ]]; then
  echo "python/python3 not found in current shell"
  exit 127
fi

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple Computer//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>

  <key>ProgramArguments</key>
  <array>
    <string>$PY_BIN</string>
    <string>scripts/retrain_entry_pipeline.py</string>
    <string>--hours</string>
    <string>72</string>
    <string>--max-markets</string>
    <string>100</string>
    <string>--min-24h-value-krw</string>
    <string>3000000000</string>
    <string>--minutes-per-market</string>
    <string>4320</string>
    <string>--max-candidates-per-market</string>
    <string>1500</string>
    <string>--candidate-min-gap-sec</string>
    <string>20</string>
    <string>--weak-sources</string>
    <string>decision_skip</string>
    <string>--default-unknown-trigger</string>
    <string>pullback</string>
    <string>--weak-weight</string>
    <string>0.25</string>
    <string>--allowed-triggers</string>
    <string>pullback</string>
    <string>--auc-min</string>
    <string>0.55</string>
    <string>--auc-drop-max</string>
    <string>0.015</string>
    <string>--min-test-rows</string>
    <string>80</string>
  </array>

  <key>WorkingDirectory</key>
  <string>$ROOT_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONPATH</key>
    <string>$ROOT_DIR</string>
  </dict>

  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>6</integer>
    <key>Minute</key>
    <integer>25</integer>
  </dict>

  <key>StandardOutPath</key>
  <string>/tmp/$LABEL.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/$LABEL.err.log</string>

  <key>RunAtLoad</key>
  <false/>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)" "$PLIST_PATH" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"
launchctl enable "gui/$(id -u)/$LABEL"

echo "installed: $PLIST_PATH"
echo "kickstart: launchctl kickstart -k gui/$(id -u)/$LABEL"
echo "status:    launchctl print gui/$(id -u)/$LABEL | egrep \"state|last exit code|pid|runs\""

