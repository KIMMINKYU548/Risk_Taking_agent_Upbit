#!/usr/bin/env zsh
set -euo pipefail

ROOT_DIR="/Users/kimminkyu/Desktop/MAIN/AGENT/Risk_Taking_agent_Upbit_ver1"
ENV_NAME="Investment_agent"
LOG_DIR="$ROOT_DIR/upbit_agent_v6/logs"
RUN_LOG="$LOG_DIR/retrain_pipeline_runner.log"

mkdir -p "$LOG_DIR"

cd "$ROOT_DIR"

# conda shim이 깨진 경우를 대비해 env python을 직접 탐색한다.
PY_BIN=""
for p in \
  "$HOME/miniconda3/envs/$ENV_NAME/bin/python" \
  "$HOME/anaconda3/envs/$ENV_NAME/bin/python" \
  "$HOME/mambaforge/envs/$ENV_NAME/bin/python" \
  "$HOME/miniforge3/envs/$ENV_NAME/bin/python" \
  "/opt/anaconda3/envs/$ENV_NAME/bin/python" \
  "/opt/homebrew/anaconda3/envs/$ENV_NAME/bin/python"; do
  if [[ -x "$p" ]]; then
    PY_BIN="$p"
    break
  fi
done

if [[ -z "${PY_BIN}" ]]; then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [error] env python not found for $ENV_NAME" >> "$RUN_LOG"
  exit 127
fi

echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [info] using python=$PY_BIN env=$ENV_NAME" >> "$RUN_LOG"

# Offline retraining only (separate from live trading process).
"$PY_BIN" scripts/retrain_segment_pipeline.py \
  --label-col label_choppy_uptrend_60m \
  --minutes-per-market 1800 \
  --pause-sec 0.2 \
  --max-retries 10 \
  --backoff-sec 0.8

