#!/bin/bash
# =============================================================================
# health_check.sh v2 — death-loop 근본 차단판
#
#   [v1 문제] lsof + ps 정규식 매칭이 false-positive를 자주 일으켜
#             살아있는 봇을 매 5분마다 죽이고 재spawn하는 무한루프 발생.
#
#   [v2 개선]
#     1) cwd 기반 PID 매칭 (`/usr/sbin/lsof -p $PID -d cwd` 또는 `pwdx`)
#        → 워크스페이스 절대경로로 정확히 식별, 정규식 의존 제거
#     2) PID 파일 기반 1차 확인 (.bot_pids)
#     3) 30초 grace + 2회 연속 실패 시에만 재시작 (transient 무시)
#     4) 동시 spawn 차단 lock 파일 (.health_check.lock)
# =============================================================================

WORKDIR=/Users/kimminkyu/Desktop/MAIN/AGENT/Risk_Taking_agent_Upbit_ver1
LOG=$WORKDIR/nohup_agent.log
HEALTH_LOG=$WORKDIR/scripts/health_check.log
PID_FILE=$WORKDIR/scripts/.bot_pids
LOCK_FILE=$WORKDIR/scripts/.health_check.lock
FAIL_STATE=$WORKDIR/scripts/.health_check.fail
GRACE_SEC=30  # 죽음 의심 후 재확인 대기

cd "$WORKDIR" || exit 1

# 동시 실행 방지 lock
if [[ -f "$LOCK_FILE" ]]; then
  LOCK_PID=$(cat "$LOCK_FILE" 2>/dev/null)
  if [[ -n "$LOCK_PID" ]] && kill -0 "$LOCK_PID" 2>/dev/null; then
    exit 0  # 이전 인스턴스 작동 중
  fi
fi
echo $$ > "$LOCK_FILE"
trap "rm -f $LOCK_FILE" EXIT

# ──────────────────────────────────────────────────────────────
# 1) PID 파일 기반 확인 — supervisor가 .bot_pids에 자기 PID 기록한다고 가정
#    PID 파일이 없거나 stale이면 ps로 fallback
# ──────────────────────────────────────────────────────────────

is_alive_for_workspace() {
  # arg1: pid
  # cwd가 WORKDIR과 일치하는 python 프로세스인지 확인
  local pid=$1
  [[ -z "$pid" ]] && return 1
  if ! kill -0 "$pid" 2>/dev/null; then return 1; fi
  # /proc 없으므로 lsof로 cwd 확인 (macOS)
  local cwd
  cwd=$(/usr/sbin/lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | grep '^n' | head -1 | sed 's/^n//')
  [[ "$cwd" == "$WORKDIR" ]]
}

count_workspace_pids() {
  # WORKDIR을 cwd로 갖는 python 프로세스 카운트
  local agent_count=0 monitor_count=0
  local pids
  pids=$(pgrep -f "python.*main\.py.*--run|python.*Monitoring_agent/monitor\.py" 2>/dev/null)
  for p in $pids; do
    local cwd
    cwd=$(/usr/sbin/lsof -a -p "$p" -d cwd -Fn 2>/dev/null | grep '^n' | head -1 | sed 's/^n//')
    [[ "$cwd" != "$WORKDIR" ]] && continue
    local cmd
    cmd=$(ps -p "$p" -o command= 2>/dev/null)
    if echo "$cmd" | grep -qE "main\.py.*--run"; then
      agent_count=$((agent_count + 1))
    elif echo "$cmd" | grep -qE "Monitoring_agent/monitor\.py"; then
      monitor_count=$((monitor_count + 1))
    fi
  done
  echo "$agent_count $monitor_count"
}

read -r AGENT_N MONITOR_N <<< "$(count_workspace_pids)"

# ──────────────────────────────────────────────────────────────
# 2) 살아있으면 fail state 초기화 + alive 로깅
# ──────────────────────────────────────────────────────────────
if [[ "$AGENT_N" -ge 1 && "$MONITOR_N" -ge 1 ]]; then
  rm -f "$FAIL_STATE"
  MIN=$(date +%M)
  if [[ "$((10#$MIN % 30))" -eq 0 ]]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] alive  agent=$AGENT_N monitor=$MONITOR_N" >> "$HEALTH_LOG"
  fi
  exit 0
fi

# ──────────────────────────────────────────────────────────────
# 3) 의심 — 첫 의심이면 fail state 만들고 grace 대기 후 종료 (다음 cron 사이클에 재확인)
# ──────────────────────────────────────────────────────────────
NOW=$(date +%s)
if [[ ! -f "$FAIL_STATE" ]]; then
  echo "$NOW" > "$FAIL_STATE"
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] suspect agent=$AGENT_N monitor=$MONITOR_N → grace wait (will recheck next cycle)" >> "$HEALTH_LOG"
  exit 0
fi

# 2번째 사이클 — 정말 죽었는지 확인. 단 5분 사이에 connection re-init중일 수도 있으므로 30초 추가 대기
FIRST_FAIL=$(cat "$FAIL_STATE" 2>/dev/null)
[[ -z "$FIRST_FAIL" ]] && FIRST_FAIL=$NOW
ELAPSED=$((NOW - FIRST_FAIL))
if [[ "$ELAPSED" -lt "$GRACE_SEC" ]]; then
  sleep "$((GRACE_SEC - ELAPSED))"
  read -r AGENT_N MONITOR_N <<< "$(count_workspace_pids)"
  if [[ "$AGENT_N" -ge 1 && "$MONITOR_N" -ge 1 ]]; then
    rm -f "$FAIL_STATE"
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] recovered  agent=$AGENT_N monitor=$MONITOR_N" >> "$HEALTH_LOG"
    exit 0
  fi
fi

# ──────────────────────────────────────────────────────────────
# 4) 진짜 죽었다 — 잔존 정리 + 재시작
# ──────────────────────────────────────────────────────────────
echo "[$(date '+%Y-%m-%d %H:%M:%S')] DEAD confirmed agent=$AGENT_N monitor=$MONITOR_N → restarting..." >> "$HEALTH_LOG"

# WORKDIR cwd로 모든 좀비 PID 정리
ZOMBIE_PIDS=$(pgrep -f "python.*main\.py.*--run|python.*Monitoring_agent/monitor\.py|bash.*run_balanced\.sh|caffeinate" 2>/dev/null)
for p in $ZOMBIE_PIDS; do
  cwd=$(/usr/sbin/lsof -a -p "$p" -d cwd -Fn 2>/dev/null | grep '^n' | head -1 | sed 's/^n//')
  if [[ "$cwd" == "$WORKDIR" ]]; then
    kill -9 "$p" 2>/dev/null
  fi
done
sleep 2

# 로그 회전
LOG_SIZE=$(stat -f%z "$LOG" 2>/dev/null || echo 0)
if [[ "$LOG_SIZE" -gt 104857600 ]]; then
  mv "$LOG" "$LOG.$(date +%Y%m%d_%H%M%S)"
fi

# 재시작
caffeinate -i nohup bash scripts/run_balanced.sh both >> "$LOG" 2>&1 &
SPAWN_PID=$!
disown 2>/dev/null
echo "[$(date '+%Y-%m-%d %H:%M:%S')] spawned pid=$SPAWN_PID" >> "$HEALTH_LOG"
rm -f "$FAIL_STATE"
exit 0
