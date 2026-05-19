#!/usr/bin/env zsh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.risktaking.segment-retrain.daily"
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
    <string>scripts/retrain_segment_pipeline.py</string>
    <string>--label-col</string>
    <string>label_choppy_uptrend_60m</string>
    <string>--minutes-per-market</string>
    <string>1800</string>
    <string>--pause-sec</string>
    <string>0.2</string>
    <string>--max-retries</string>
    <string>10</string>
    <string>--backoff-sec</string>
    <string>0.8</string>
  </array>

  <key>WorkingDirectory</key>
  <string>$ROOT_DIR</string>

  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>6</integer>
    <key>Minute</key>
    <integer>10</integer>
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
