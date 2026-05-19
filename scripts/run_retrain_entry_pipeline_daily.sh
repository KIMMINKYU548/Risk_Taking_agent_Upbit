#!/usr/bin/env zsh
set -euo pipefail

ROOT_DIR="/Users/kimminkyu/Desktop/MAIN/AGENT/Risk_Taking_agent_Upbit_ver1"
ENV_NAME="Investment_agent"
LOG_DIR="$ROOT_DIR/upbit_agent_v6/logs"
RUN_LOG="$LOG_DIR/retrain_entry_pipeline_runner.log"

mkdir -p "$LOG_DIR"
cd "$ROOT_DIR"
export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"

# conda shim 이슈를 피하기 위해 env python을 직접 탐색
PY_BIN=""
for p in \
  "$HOME/miniconda3/envs/$ENV_NAME/bin/python" \
  "$HOME/anaconda3/envs/$ENV_NAME/bin/python" \
  "$HOME/mambaforge/envs/$ENV_NAME/bin/python" \
  "$HOME/miniforge3/envs/$ENV_NAME/bin/python" \
  "/opt/anaconda3/envs/$ENV_NAME/bin/python" \
  "/opt/homebrew/anaconda3/envs/$ENV_NAME/bin/python" \
  "/opt/homebrew/Caskroom/miniconda/base/envs/$ENV_NAME/bin/python"; do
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

"$PY_BIN" scripts/retrain_entry_pipeline.py \
  --hours 72 \
  --max-markets 100 \
  --min-24h-value-krw 3000000000 \
  --minutes-per-market 4320 \
  --max-candidates-per-market 1500 \
  --candidate-min-gap-sec 20 \
  --weak-sources decision_skip \
  --default-unknown-trigger pullback \
  --weak-weight 0.25 \
  --allowed-triggers pullback \
  --auc-min 0.55 \
  --auc-drop-max 0.015 \
  --min-test-rows 80

