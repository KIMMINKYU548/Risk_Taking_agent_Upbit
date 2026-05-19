"""
memory_update.py
================
AGENT_STATE.md의 장기 기억(LTM)을 CLI로 업데이트하는 도구.

사용법:
    # 핵심 결정 추가
    python scripts/memory_update.py add-decision "2026-03-24: ai_gate_threshold 0.45→0.50 조정"

    # 진행 작업 완료 처리
    python scripts/memory_update.py done-task "SC14 shadow WR"

    # 이슈 추가
    python scripts/memory_update.py add-issue "SC14 진입 후 시장 역전 패턴 발견"

    # 현재 LTM 출력
    python scripts/memory_update.py show
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE_FILE = ROOT / "AGENT_STATE.md"


def _load_ltm():
    content = STATE_FILE.read_text(encoding="utf-8")
    m = re.search(r"```json\s*<!-- LTM -->(.*?)```", content, re.DOTALL)
    if m:
        return json.loads(m.group(1).strip()), content
    return {}, content


def _save_ltm(ltm, content):
    ltm_json = json.dumps(ltm, ensure_ascii=False, indent=2)
    new_content = re.sub(
        r"```json\s*<!-- LTM -->.*?```",
        f"```json\n<!-- LTM -->\n{ltm_json}\n```",
        content,
        flags=re.DOTALL,
    )
    STATE_FILE.write_text(new_content, encoding="utf-8")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return

    cmd = sys.argv[1]
    ltm, content = _load_ltm()

    if cmd == "add-decision":
        msg = sys.argv[2]
        ltm.setdefault("key_decisions", []).append(msg)
        ltm["key_decisions"] = ltm["key_decisions"][-20:]  # 최근 20개 유지
        _save_ltm(ltm, content)
        print(f"✅ 결정 추가: {msg}")

    elif cmd == "add-task":
        msg = sys.argv[2]
        ltm.setdefault("pending_tasks", []).append(msg)
        _save_ltm(ltm, content)
        print(f"✅ 작업 추가: {msg}")

    elif cmd == "done-task":
        keyword = sys.argv[2]
        tasks = ltm.get("pending_tasks", [])
        new_tasks = [t for t in tasks if keyword not in t]
        removed = [t for t in tasks if keyword in t]
        ltm["pending_tasks"] = new_tasks
        _save_ltm(ltm, content)
        print(f"✅ 완료 처리: {removed}")

    elif cmd == "add-issue":
        msg = sys.argv[2]
        ltm.setdefault("known_issues", []).append(msg)
        _save_ltm(ltm, content)
        print(f"✅ 이슈 추가: {msg}")

    elif cmd == "resolve-issue":
        keyword = sys.argv[2]
        issues = ltm.get("known_issues", [])
        new_issues = [i for i in issues if keyword not in i]
        removed = [i for i in issues if keyword in i]
        ltm["known_issues"] = new_issues
        _save_ltm(ltm, content)
        print(f"✅ 이슈 해결: {removed}")

    elif cmd == "show":
        print(json.dumps(ltm, ensure_ascii=False, indent=2))

    else:
        print(f"알 수 없는 명령: {cmd}")
        print(__doc__)


if __name__ == "__main__":
    main()
