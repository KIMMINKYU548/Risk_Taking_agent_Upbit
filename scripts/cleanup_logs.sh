#!/bin/bash
# =============================================================================
# cleanup_logs.sh — 로그 자동 정리 스크립트
# 매일 새벽 4시 cron 실행 권장
# crontab: 0 4 * * * bash /Users/kimminkyu/Desktop/MAIN/AGENT/Risk_Taking_agent_Upbit_ver1/scripts/cleanup_logs.sh >> /tmp/cleanup_logs.log 2>&1
# =============================================================================

AGENT_LOGS="/Volumes/One Touch/upbit_agent_logs"
MON_LOGS="/Volumes/One Touch/monitor_agent_logs"
LOG_FILE="/tmp/cleanup_logs.log"
TIMESTAMP=$(date '+%Y-%m-%d %H:%M:%S')

echo "[$TIMESTAMP] cleanup_logs.sh 시작"

# One Touch 마운트 확인
if [ ! -d "/Volumes/One Touch" ]; then
  echo "[$TIMESTAMP] ERROR: One Touch 미연결 — 정리 건너뜀"
  exit 1
fi

# ── 1. 주요 jsonl 파일 최근 1000줄 유지 ─────────────────
python3 - << 'PYEOF'
import os

for logdir, fname in [
    ("/Volumes/One Touch/upbit_agent_logs", "decisions.jsonl"),
    ("/Volumes/One Touch/upbit_agent_logs", "errors.jsonl"),
    ("/Volumes/One Touch/upbit_agent_logs", "spikes.jsonl"),
    ("/Volumes/One Touch/monitor_agent_logs", "monitor_events.jsonl"),
]:
    fpath = os.path.join(logdir, fname)
    if not os.path.exists(fpath):
        continue
    sz_before = os.path.getsize(fpath)
    with open(fpath, "rb") as f:
        data = f.read()
    lines = data.splitlines(keepends=True)
    if len(lines) <= 1000:
        continue
    keep = lines[-1000:]
    with open(fpath, "wb") as f:
        f.truncate(0)
        for line in keep:
            f.write(line)
    sz_after = os.path.getsize(fpath)
    print(f"  jsonl trim: {fname} {sz_before//1024}KB -> {sz_after//1024}KB")
PYEOF

# ── 2. CSV 파일: 최신 300개 유지, 나머지 삭제 ────────────
python3 - << 'PYEOF'
import os, glob

AGENT_LOGS = "/Volumes/One Touch/upbit_agent_logs"
csv_files = sorted(
    [(f, os.path.getmtime(os.path.join(AGENT_LOGS, f)))
     for f in os.listdir(AGENT_LOGS) if f.endswith('.csv')
     and os.path.isfile(os.path.join(AGENT_LOGS, f))],
    key=lambda x: x[1]
)
keep_n = 300
to_del = csv_files[:-keep_n] if len(csv_files) > keep_n else []
deleted = freed = 0
for fname, _ in to_del:
    fp = os.path.join(AGENT_LOGS, fname)
    try:
        freed += os.path.getsize(fp)
        os.remove(fp)
        deleted += 1
    except Exception as e:
        print(f"  CSV 삭제 오류: {e}")
if deleted:
    print(f"  CSV 삭제: {deleted}개, {freed//1024//1024}MB 확보 (최신 {len(csv_files)-deleted}개 보존)")
else:
    print(f"  CSV: {len(csv_files)}개 (정리 불필요)")
PYEOF

# ── 3. 번호 붙은 구형 jsonl 전체 삭제 ───────────────────
python3 - << 'PYEOF'
import os, glob

for logdir in ["/Volumes/One Touch/upbit_agent_logs", "/Volumes/One Touch/monitor_agent_logs"]:
    patterns = [
        "spikes [0-9]*.jsonl", "errors [0-9]*.jsonl",
        "decisions [0-9]*.jsonl", "monitor_events [0-9]*.jsonl",
        "shadow_entry_dataset [0-9]*.jsonl",
    ]
    deleted = freed = 0
    for pat in patterns:
        for fp in glob.glob(os.path.join(logdir, pat)):
            try:
                freed += os.path.getsize(fp)
                os.remove(fp)
                deleted += 1
            except:
                pass
    if deleted:
        print(f"  구형 jsonl 삭제 ({os.path.basename(logdir)}): {deleted}개, {freed//1024//1024}MB")
PYEOF

# ── 4. 내장 SSD 여유 공간 보고 ──────────────────────────
AVAIL=$(df -h / | tail -1 | awk '{print $4}')
OT_AVAIL=$(df -h "/Volumes/One Touch" | tail -1 | awk '{print $4}')
echo "[$TIMESTAMP] 완료 — 내장SSD 여유: $AVAIL / One Touch 여유: $OT_AVAIL"
