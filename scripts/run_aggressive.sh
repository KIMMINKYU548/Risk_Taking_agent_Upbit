#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-both}" # agent | monitor | both

run_agent() {
  cd "$ROOT_DIR"
  python main.py \
    --run \
    --live \
    --strategy-mode hybrid \
    --entry-order-mode maker_first \
    --maker-first-ttl-sec 1.2 \
    --maker-first-requote-count 2 \
    --maker-first-fallback \
    --maker-first-fallback-max-spread-pct 0.0028 \
    --pullback-min-ratio 0.25 \
    --pullback-max-ratio 0.60 \
    --pullback-confirm-cvd10-min 0.0 \
    --pullback-confirm-cvd-slope-min 0.0
}

run_monitor() {
  cd "$ROOT_DIR"
  UPBIT_MONITOR_ATR_ENABLED=true \
  UPBIT_MONITOR_ATR_STOP_MULT=1.2 \
  UPBIT_MONITOR_ATR_TRAIL_START_MULT=2.5 \
  UPBIT_MONITOR_ATR_TRAIL_STOP_MULT=1.5 \
  python Monitoring_agent/monitor.py
}

case "$MODE" in
  agent)
    run_agent
    ;;
  monitor)
    run_monitor
    ;;
  both)
    run_monitor &
    MONITOR_PID=$!
    trap 'kill "$MONITOR_PID" >/dev/null 2>&1 || true' EXIT
    run_agent
    ;;
  *)
    echo "Usage: $0 [agent|monitor|both]"
    exit 1
    ;;
esac

