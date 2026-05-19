"""
daily_briefing.py  ─  트레이딩 에이전트 리치 터미널 대시보드
=============================================================
실행:
    python scripts/daily_briefing.py            # 전체 리포트
    python scripts/daily_briefing.py --no-ai    # LLM 인사이트 생략 (빠름)
    python scripts/daily_briefing.py --today    # 오늘 거래 테이블만

출력:
  ① 시스템 상태          ─ 프로세스 헬스체크
  ② 오늘 실거래 테이블   ─ 종목/매수가/청산가/시각/PnL/수수료
  ③ AI 모델 현황         ─ AUC 게이지 바, 전일 대비 추세, n_train 변화
  ④ 시나리오 성과 테이블 ─ 전체 누적 + 7일 대비 승률/PnL
  ⑤ AI 인사이트          ─ GPT-4o-mini 자동 생성 (--no-ai 로 생략 가능)

추가:
  AGENT_STATE.md 자동 갱신 (기존 LTM 보존)
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# ── 경로 ─────────────────────────────────────────────────────────────────────
ROOT_DIR = Path(__file__).resolve().parents[1]
LOGS_DIR = ROOT_DIR / "upbit_agent_v6" / "logs"
CONFIG_DIR = ROOT_DIR / "upbit_agent_v6" / "config"

KST = timezone(timedelta(hours=9))
NOW_KST = datetime.now(KST)
TODAY_STR = NOW_KST.strftime("%Y-%m-%d")
TS_STR = NOW_KST.strftime("%Y-%m-%d %H:%M KST")

FEE_RATE = 0.0005  # Upbit 수수료 0.05%

# ── Rich imports ──────────────────────────────────────────────────────────────
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.columns import Columns
from rich.text import Text
from rich import box
from rich.rule import Rule
from rich.align import Align

console = Console(width=120)


# ══════════════════════════════════════════════════════════════════════════════
#  헬퍼
# ══════════════════════════════════════════════════════════════════════════════

def _sf(v, default: float = 0.0) -> float:
    try:
        return float(v) if v not in (None, "", "nan") else default
    except Exception:
        return default


def _gauge(value: float, lo: float = 0.0, hi: float = 1.0, width: int = 20) -> str:
    """ASCII 게이지 바  ████░░░░  0~100%"""
    pct = max(0.0, min(1.0, (value - lo) / (hi - lo) if hi != lo else 0))
    filled = int(pct * width)
    bar = "█" * filled + "░" * (width - filled)
    return f"[{'green' if pct >= 0.6 else 'yellow' if pct >= 0.4 else 'red'}]{bar}[/] {value:.4f}"


def _trend(now: float, prev: float, fmt: str = ".4f") -> str:
    if prev == 0:
        return "[dim]N/A[/]"
    d = now - prev
    if abs(d) < 1e-6:
        return "[dim]→ ±0[/]"
    color = "green" if d > 0 else "red"
    arrow = "↑" if d > 0 else "↓"
    return f"[{color}]{arrow}{abs(d):{fmt}}[/]"


def _pnl_color(pct: float) -> str:
    c = "green" if pct > 0 else ("red" if pct < 0 else "dim")
    return f"[{c}]{pct:+.3f}%[/]"


# ══════════════════════════════════════════════════════════════════════════════
#  1. 데이터 수집
# ══════════════════════════════════════════════════════════════════════════════

def _collect_monitor_exits(lookback_days: int = 30) -> list[dict]:
    """monitor_events*.jsonl 파일 전체에서 sell_sent 이벤트를 수집한다.

    sell_sent는 모니터가 실제 매도 주문을 보낸 시점의 이벤트로
    entry, price, pnl_pct, net_pnl_krw_est 등 완전한 PnL 정보를 포함한다.
    이 함수의 결과가 position_reconciled_closed 기반 데이터보다 우선 사용된다.
    """
    cutoff_ts = (NOW_KST - timedelta(days=lookback_days)).timestamp()
    monitor_dir = ROOT_DIR / "Monitoring_agent" / "logs"
    exits: list[dict] = []

    for fpath in sorted(monitor_dir.glob("monitor_events*.jsonl")):
        try:
            with fpath.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if d.get("status") != "sell_sent":
                        continue
                    ts = d.get("ts", 0)
                    if ts < cutoff_ts:
                        continue
                    market = str(d.get("market", ""))
                    pnl = d.get("pnl_pct")
                    if pnl is None:
                        continue
                    exits.append({
                        "market": market,
                        "ts": float(ts),
                        "pnl_pct": float(pnl),
                        "win": float(pnl) > 0,
                        "reason": str(d.get("reason", "monitor")),
                        "_source": "sell_sent",
                    })
        except Exception:
            continue

    return exits


def _collect_closed_positions(lookback_days: int = 30) -> list[dict]:
    """errors.jsonl 에서 position_reconciled_closed 이벤트 수집.

    우선순위:
    1. monitor_events*.jsonl의 sell_sent — 완전한 PnL 정보 포함
    2. errors.jsonl의 position_reconciled_closed + loss_cooldown_armed 매칭 (fallback)

    IOC 미체결로 즉시 reconcile된 거래(sell_sent 없는 경우)는
    loss_cooldown_armed 매칭을 시도하되, 매칭 실패 시 집계에서 제외된다.
    """
    cutoff_ts = (NOW_KST - timedelta(days=lookback_days)).timestamp()

    # ── 1순위: monitor_events sell_sent ─────────────────────────────────────
    monitor_exits = _collect_monitor_exits(lookback_days)
    # (market, 1분 단위 ts) 인덱스 — 중복 제거에 사용
    monitor_keys: dict[tuple, dict] = {}
    for e in monitor_exits:
        key = (e["market"], int(e["ts"] // 60))
        if key not in monitor_keys:
            monitor_keys[key] = e

    # ── 2순위: errors.jsonl reconciled + cooldown 매칭 ───────────────────────
    errors_path = LOGS_DIR / "errors.jsonl"
    if not errors_path.exists():
        return list(monitor_keys.values())

    reconciled: list[dict] = []
    cooldown_events: list[dict] = []

    for line in errors_path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        ts = d.get("ts", 0)
        if ts < cutoff_ts:
            continue
        ctx = d.get("context", "")
        if ctx == "position_reconciled_closed":
            reconciled.append({"market": d.get("market", ""), "ts": float(ts)})
        elif ctx == "loss_cooldown_armed":
            pnl = d.get("pnl_pct")
            if pnl is not None:
                cooldown_events.append({
                    "market": d.get("market", ""),
                    "ts": float(ts),
                    "pnl_pct": float(pnl),
                })

    # position_reconciled_closed ↔ loss_cooldown_armed 매칭 (same market, ±60s)
    used_cooldown: set[int] = set()
    for rec in reconciled:
        # sell_sent 이미 있는 경우 스킵 (중복 방지)
        mkt_key = (rec["market"], int(rec["ts"] // 60))
        if mkt_key in monitor_keys:
            continue
        best = None
        for i, c in enumerate(cooldown_events):
            if i in used_cooldown:
                continue
            if c["market"] == rec["market"] and abs(c["ts"] - rec["ts"]) <= 60:
                if best is None or abs(c["ts"] - rec["ts"]) < abs(best[1]["ts"] - rec["ts"]):
                    best = (i, c)
        if best is not None:
            used_cooldown.add(best[0])
            pnl = best[1]["pnl_pct"]
            rec["pnl_pct"] = pnl
            rec["win"] = pnl > 0
            rec["_source"] = "reconciled"
            monitor_keys[mkt_key] = rec

    # ts 기준 정렬 — collect_trades의 순차 매칭(next + _used 플래그)이 올바르게 작동하려면 필수
    return sorted(monitor_keys.values(), key=lambda x: x["ts"])


def collect_trades(lookback_days: int = 30) -> dict:
    """trades.jsonl + errors.jsonl(position_reconciled_closed) 에서 청산 기록 추출"""
    trades_path = LOGS_DIR / "trades.jsonl"
    shadow_csv = LOGS_DIR / "shadow_entry_dataset.csv"

    cutoff = NOW_KST - timedelta(days=lookback_days)

    # ── errors.jsonl 에서 청산 완료 이벤트 수집 ──────────
    closed_events = _collect_closed_positions(lookback_days)

    # ── Shadow CSV 에서 청산 정보 추출 ──────────────────
    shadow_rows: list[dict] = []
    if shadow_csv.exists():
        with shadow_csv.open() as f:
            shadow_rows = list(csv.DictReader(f))

    today_real_trades = []
    all_real_trades = []

    # shadow CSV 기준으로 실거래 행 추출 (is_real 컬럼이 있을 때만)
    for row in shadow_rows:
        ts_str = str(row.get("entry_ts", ""))
        try:
            ts = datetime.fromisoformat(ts_str).replace(tzinfo=KST) if ts_str else None
        except Exception:
            ts = None

        if ts and ts < cutoff:
            continue

        is_real = str(row.get("is_real", "0")) in ("1", "1.0", "true", "True")
        if not is_real:
            continue

        entry_price = _sf(row.get("entry_price", 0))
        exit_price = _sf(row.get("exit_price", 0))
        exit_reason = row.get("exit_reason", "")
        pnl_pct = _sf(row.get("label_sum_exit_pnl_pct", 0))
        scenario = row.get("scenario_id", row.get("entry_trigger", "?"))
        market = row.get("market", "?")
        label_win = str(row.get("label_win", "")) in ("1", "1.0")

        trade_rec = {
            "market": market,
            "scenario": scenario,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "exit_reason": exit_reason,
            "pnl_pct": pnl_pct,
            "win": label_win,
            "ts_kst": ts_str,
            "fee_krw": entry_price * FEE_RATE * 2 if entry_price > 0 else 0,
        }

        all_real_trades.append(trade_rec)
        if ts_str.startswith(TODAY_STR):
            today_real_trades.append(trade_rec)

    # ── trades.jsonl 에서 오늘 진입 수집 + 청산 여부 판별 ──
    today_entries_raw = []
    if trades_path.exists():
        for line in trades_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if not str(d.get("ts_kst", "")).startswith(TODAY_STR):
                continue

            entry_ts = d.get("ts", 0)
            market = d.get("market", "")

            # errors.jsonl 청산 이벤트와 매칭: 동일 마켓, 진입 이후 청산된 경우
            # 동일 종목 중복 진입이 있을 수 있으므로 아직 사용되지 않은 이벤트 중 가장 빠른 것을 선택
            matched_close = next(
                (c for c in closed_events
                 if c["market"] == market and c["ts"] > entry_ts
                 and not c.get("_used")),
                None,
            )
            if matched_close is not None:
                matched_close["_used"] = True
            d["_is_closed"] = matched_close is not None
            d["_closed_ts"] = matched_close["ts"] if matched_close else None
            d["_pnl_pct"] = matched_close["pnl_pct"] if matched_close else None
            d["_win"] = matched_close["win"] if matched_close else None
            today_entries_raw.append(d)

    return {
        "today_trades": today_real_trades,
        "all_trades": all_real_trades,
        "today_entries_raw": today_entries_raw,
        "closed_events": closed_events,
    }


def collect_shadow_stats() -> dict:
    """Shadow 시나리오별 전체 누적 성과"""
    shadow_csv = LOGS_DIR / "shadow_entry_dataset.csv"
    if not shadow_csv.exists():
        return {}

    rows = list(csv.DictReader(shadow_csv.open()))
    cutoff_7d = NOW_KST - timedelta(days=7)

    sc_all: dict[str, list] = defaultdict(list)
    sc_7d: dict[str, list] = defaultdict(list)

    for r in rows:
        sc_id = r.get("scenario_id") or r.get("entry_trigger", "unknown")
        sc_all[sc_id].append(r)
        ts_str = str(r.get("entry_ts", ""))
        try:
            ts = datetime.fromisoformat(ts_str).replace(tzinfo=KST)
            if ts >= cutoff_7d:
                sc_7d[sc_id].append(r)
        except Exception:
            pass

    def _stat(rows_list):
        if not rows_list:
            return {"n": 0, "wr": 0.0, "avg_pnl": 0.0, "total_pnl": 0.0}
        wins = sum(1 for r in rows_list if str(r.get("label_win", "0")) in ("1", "1.0"))
        pnls = [_sf(r.get("label_sum_exit_pnl_pct", 0)) for r in rows_list]
        n = len(rows_list)
        return {
            "n": n,
            "wr": wins / n if n else 0.0,
            "avg_pnl": sum(pnls) / n if n else 0.0,
            "total_pnl": sum(pnls),
        }

    return {
        "all": {k: _stat(v) for k, v in sc_all.items()},
        "7d": {k: _stat(v) for k, v in sc_7d.items()},
    }


def collect_model_history() -> list[dict]:
    """모든 ml_entry_model_report_*.json 파일에서 AUC 이력 수집"""
    reports = sorted(LOGS_DIR.glob("ml_entry_model_report_2*.json"))
    history = []
    for p in reports:
        try:
            r = json.loads(p.read_text())
            # 파일명에서 날짜 파싱
            m = re.search(r"(\d{8})_(\d{6})", p.name)
            ts_str = "unknown"
            if m:
                d, t = m.group(1), m.group(2)
                ts_str = f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}"
            history.append({
                "file": p.name,
                "ts": ts_str,
                "auc": _sf(r.get("auc", 0)),
                "n_train": r.get("n_train", 0),
                "n_test": r.get("n_test", 0),
                "model_kind": r.get("model_kind", "?"),
                "recommended": r.get("recommended", {}),
            })
        except Exception:
            pass
    return history


def collect_model_stats() -> dict:
    active_report = LOGS_DIR / "ml_entry_model_report.json"
    sc14_report = LOGS_DIR / "sc14_entry_model_report.json"
    result = {}

    if active_report.exists():
        try:
            r = json.loads(active_report.read_text())
            rec = r.get("recommended") or {}
            result["active"] = {
                "auc": _sf(r.get("auc", 0)),
                "n_train": r.get("n_train", 0),
                "n_test": r.get("n_test", 0),
                "threshold": rec.get("threshold"),
                "win_rate": rec.get("win_rate_pct"),
                "rec_n": rec.get("n"),
                "threshold_rows": r.get("threshold_rows", []),
                "model_kind": r.get("model_kind", "torch"),
            }
        except Exception:
            pass

    if sc14_report.exists():
        try:
            r = json.loads(sc14_report.read_text())
            rec = r.get("recommended") or {}
            result["sc14"] = {
                "auc": _sf(r.get("auc", 0)),
                "n_train": r.get("n_train", 0),
                "threshold": rec.get("threshold"),
                "win_rate": rec.get("win_rate_pct"),
                "rec_n": rec.get("n"),
            }
        except Exception:
            pass

    # CT daemon 통계
    ct_log = ROOT_DIR / "nohup_ct.log"
    if ct_log.exists():
        lines = ct_log.read_text().splitlines()[-500:]
        promotions, rejections = [], []
        total_trains = 0
        for ln in lines:
            if "PROMOTED" in ln:
                promotions.append(ln.strip())
            elif "REJECTED" in ln:
                rejections.append(ln.strip())
            if "total_trains=" in ln:
                m = re.search(r"total_trains=(\d+)", ln)
                if m:
                    total_trains = int(m.group(1))
        result["total_trains"] = total_trains
        result["recent_promotions"] = promotions[-3:]
        result["recent_rejections"] = rejections[-3:]

    return result


def collect_system_health() -> dict:
    result = {}
    try:
        out = subprocess.check_output(["ps", "aux"], text=True, stderr=subprocess.DEVNULL)
        lines = out.splitlines()
        result["main_agent"] = any("main.py" in l and "grep" not in l for l in lines)
        result["shadow_trader"] = any("shadow_trader_daemon" in l and "grep" not in l for l in lines)
        result["ct_daemon"] = any("continuous_trainer_daemon" in l and "grep" not in l for l in lines)
    except Exception:
        pass

    run_sh = ROOT_DIR / "scripts" / "run_balanced.sh"
    if run_sh.exists():
        content = run_sh.read_text()
        cfg = {}
        for key, pat in [
            ("ai_gate_threshold", r"--ai-gate-threshold\s+([\d.]+)"),
            ("pullback_rule_score_min", r"--pullback-rule-score-min\s+([\d.]+)"),
            ("segment_soft_block", r"--segment-model-soft-block-threshold\s+([\d.]+)"),
            ("pullback_entry_pct_max", r"--pullback-entry-pct-change-max\s+([\d.]+)"),
        ]:
            m = re.search(pat, content)
            if m:
                cfg[key] = m.group(1)
        result["config"] = cfg

    blocks_path = CONFIG_DIR / "loss_regression_blocks.json"
    if blocks_path.exists():
        try:
            blocks = json.loads(blocks_path.read_text())
            result["blocked_scenarios"] = blocks.get("blocked_scenarios", [])
            result["blocked_hours"] = blocks.get("blocked_hours", [])
        except Exception:
            result["blocked_scenarios"] = []
            result["blocked_hours"] = []

    return result


# ══════════════════════════════════════════════════════════════════════════════
#  2. 터미널 렌더링
# ══════════════════════════════════════════════════════════════════════════════

def render_system_status(health: dict):
    console.rule("[bold cyan]① 시스템 상태[/]", style="cyan")

    icons = {True: "[bold green]● RUNNING[/]", False: "[bold red]● STOPPED[/]"}
    tbl = Table(box=box.SIMPLE_HEAVY, show_header=True, header_style="bold cyan")
    tbl.add_column("프로세스", style="white")
    tbl.add_column("상태", justify="center")
    tbl.add_column("설명")

    tbl.add_row("Main Agent (main.py)", icons[health.get("main_agent", False)], "실거래 진입·관리")
    tbl.add_row("Shadow Trader", icons[health.get("shadow_trader", False)], "가상매매 데이터 수집")
    tbl.add_row("CT Daemon", icons[health.get("ct_daemon", False)], "연속 AI 모델 학습")

    cfg = health.get("config", {})
    console.print(tbl)

    # 현재 파라미터
    param_tbl = Table(box=box.SIMPLE, show_header=False, padding=(0, 1))
    param_tbl.add_column("파라미터", style="dim")
    param_tbl.add_column("값", style="bold yellow")
    for k, v in cfg.items():
        param_tbl.add_row(k, v)
    blocked_sc = health.get("blocked_scenarios", [])
    blocked_hr = health.get("blocked_hours", [])
    param_tbl.add_row("차단 시나리오", ", ".join(blocked_sc) or "없음")
    param_tbl.add_row("차단 시간대", ", ".join(str(h) for h in blocked_hr) or "없음")
    console.print(Panel(param_tbl, title="현재 활성 파라미터", border_style="dim"))


def render_today_trades(trade_data: dict):
    console.rule("[bold cyan]② 오늘 실거래 기록[/]", style="cyan")

    today_entries = trade_data.get("today_entries_raw", [])
    today_trades = trade_data.get("today_trades", [])

    if not today_entries and not today_trades:
        console.print("[dim]  오늘 실거래 없음[/]")
        return

    tbl = Table(
        box=box.ROUNDED, show_header=True, header_style="bold white",
        title=f"[bold]{TODAY_STR} 실거래 내역[/]",
    )
    tbl.add_column("시각 (KST)", style="dim", width=19)
    tbl.add_column("종목", style="bold cyan", width=16)
    tbl.add_column("시나리오", width=16)
    tbl.add_column("매수가", justify="right", width=12)
    tbl.add_column("청산가", justify="right", width=12)
    tbl.add_column("청산사유", width=10)
    tbl.add_column("PnL", justify="right", width=10)
    tbl.add_column("수수료(추정)", justify="right", width=12)
    tbl.add_column("결과", justify="center", width=6)

    # shadow CSV 기반 오늘 실거래 행
    for tr in today_trades:
        pnl = tr["pnl_pct"]
        fee = tr["entry_price"] * FEE_RATE * 2
        tbl.add_row(
            str(tr["ts_kst"])[:19],
            tr["market"],
            tr["scenario"],
            f"{tr['entry_price']:,.2f}",
            f"{tr['exit_price']:,.2f}" if tr["exit_price"] else "[dim]보유중[/]",
            tr["exit_reason"] or "[dim]-[/]",
            _pnl_color(pnl * 100),
            f"≈{fee:.0f}원",
            "[green]WIN[/]" if tr["win"] else ("[red]LOSS[/]" if tr["exit_price"] else "[yellow]OPEN[/]"),
        )

    # trades.jsonl 진입 목록 — _is_closed 필드로 청산 여부 판별
    already_keys = {(tr["market"], str(tr["ts_kst"])[:16]) for tr in today_trades}
    n_reconciled_closed = 0
    n_open = 0
    for e in today_entries:
        mkt = e.get("market", "?")
        entry_key = (mkt, str(e.get("ts_kst", ""))[:16])
        if entry_key in already_keys:
            continue

        is_closed = e.get("_is_closed", False)
        closed_ts = e.get("_closed_ts")
        price = _sf(e.get("price", 0))

        if is_closed:
            pnl_pct_val = e.get("_pnl_pct")
            win_val = e.get("_win")
            if pnl_pct_val is None:
                # IOC 미체결 즉시 reconcile — 실제 포지션 미보유, 집계 제외
                tbl.add_row(
                    str(e.get("ts_kst", ""))[:19],
                    mkt,
                    e.get("scenario_id", e.get("entry_trigger", "?")),
                    f"{price:,.2f}",
                    "[dim]미체결[/]",
                    "[dim]ioc_cancel[/]",
                    "[dim]-[/]",
                    "[dim]-[/]",
                    "[dim]CANCEL[/]",
                )
                continue  # 승/패 집계 및 n_reconciled_closed 에 포함하지 않음
            n_reconciled_closed += 1
            closed_dt = (
                datetime.fromtimestamp(closed_ts, tz=KST).strftime("%H:%M:%S")
                if closed_ts else "?"
            )
            pnl_str = _pnl_color(pnl_pct_val * 100)
            if win_val is True:
                result_str = "[green]WIN[/]"
            elif win_val is False:
                result_str = "[red]LOSS[/]"
            else:
                result_str = "[dim]CLOSED[/]"
            close_source = e.get("_source", "reconciled")
            tbl.add_row(
                str(e.get("ts_kst", ""))[:19],
                mkt,
                e.get("scenario_id", e.get("entry_trigger", "?")),
                f"{price:,.2f}",
                f"[dim]청산({closed_dt})[/]",
                f"[dim]{close_source}[/]",
                pnl_str,
                f"≈{price * FEE_RATE * 2:.0f}원",
                result_str,
            )
        else:
            n_open += 1
            tbl.add_row(
                str(e.get("ts_kst", ""))[:19],
                mkt,
                e.get("scenario_id", e.get("entry_trigger", "?")),
                f"{price:,.2f}",
                "[yellow]보유중[/]",
                "[yellow]open[/]",
                "[dim]-[/]",
                f"≈{price * FEE_RATE:.0f}원",
                "[yellow]OPEN[/]",
            )

    console.print(tbl)

    # 오늘 요약 — shadow CSV 기반 today_trades + reconciled 기반 entries 통합
    shadow_closed = [t for t in today_trades if t["exit_price"]]
    shadow_wins = [t for t in shadow_closed if t["win"]]
    shadow_pnl = sum(t["pnl_pct"] for t in shadow_closed)

    # reconciled 항목 중 PnL 있는 것만 집계
    rec_with_pnl = [e for e in today_entries if e.get("_is_closed") and e.get("_pnl_pct") is not None]
    rec_wins = [e for e in rec_with_pnl if e.get("_win") is True]
    rec_losses = [e for e in rec_with_pnl if e.get("_win") is False]
    rec_pnl = sum(e["_pnl_pct"] for e in rec_with_pnl)

    total_wins = len(shadow_wins) + len(rec_wins)
    total_losses = (len(shadow_closed) - len(shadow_wins)) + len(rec_losses)
    total_pnl = shadow_pnl + rec_pnl
    total_closed_count = len(shadow_closed) + n_reconciled_closed
    pnl_known = len(rec_with_pnl)
    pnl_unknown = n_reconciled_closed - pnl_known

    pnl_note = f" (PnL집계={pnl_known}건, 미확인={pnl_unknown}건)" if pnl_unknown > 0 else ""
    summary = (
        f"  진입 [bold]{len(today_entries)}[/]건  │  "
        f"청산 [bold]{total_closed_count}[/]건 (reconciled={n_reconciled_closed})  │  "
        f"승/패 [green]{total_wins}[/]/[red]{total_losses}[/]{pnl_note}  │  "
        f"총PnL {_pnl_color(total_pnl * 100)}  │  "
        f"보유중 [yellow]{n_open}[/]건"
    )
    console.print(summary)


def render_model_status(model_stats: dict, model_history: list[dict]):
    console.rule("[bold cyan]③ AI 모델 현황[/]", style="cyan")

    active = model_stats.get("active", {})
    sc14 = model_stats.get("sc14", {})
    total_trains = model_stats.get("total_trains", 0)

    # ── AUC 추세 (이력 기반) ──
    auc_vals = [h["auc"] for h in model_history if h["auc"] > 0]
    prev_auc = auc_vals[-2] if len(auc_vals) >= 2 else 0.0
    curr_auc = active.get("auc", 0.0)

    # 상단 요약 패널
    summary_lines = [
        f"  [bold]Pullback 모델 AUC:[/]  {_gauge(curr_auc, 0.5, 1.0, 24)}  {_trend(curr_auc, prev_auc)}  (전일 {prev_auc:.4f})",
        f"  [bold]SC14 모델 AUC:   [/]  {_gauge(sc14.get('auc', 0), 0.5, 1.0, 24)}",
        f"  [bold]n_train:[/]  {active.get('n_train', '?')} (test={active.get('n_test', '?')})  │  총 학습 사이클 [bold yellow]{total_trains}[/]회",
        f"  [bold]추천 임계값:[/]  {active.get('threshold', 'N/A'):.4f}  │  추천 WR: {active.get('win_rate', 'N/A'):.1f}%  (n={active.get('rec_n', '?')})",
    ]
    console.print(Panel("\n".join(summary_lines), title="Pullback / SC14 모델", border_style="blue"))

    # ── AUC 이력 테이블 (최근 10건) ──────────────────────────────
    hist_tbl = Table(box=box.SIMPLE, header_style="bold white", title="모델 학습 이력 (최근 10건)")
    hist_tbl.add_column("학습시각", style="dim", width=17)
    hist_tbl.add_column("AUC", justify="right", width=8)
    hist_tbl.add_column("AUC 게이지", width=26)
    hist_tbl.add_column("n_train", justify="right", width=8)
    hist_tbl.add_column("추세", justify="center", width=8)

    prev = 0.0
    for h in model_history[-10:]:
        auc = h["auc"]
        trend = _trend(auc, prev) if prev else "[dim]첫기록[/]"
        hist_tbl.add_row(
            h["ts"][:16],
            f"{auc:.4f}",
            _gauge(auc, 0.5, 1.0, 20),
            str(h["n_train"]),
            trend,
        )
        prev = auc
    console.print(hist_tbl)

    # ── 임계값별 성능 표 (현재 모델) ──────────────────────────────
    threshold_rows = active.get("threshold_rows", [])
    if threshold_rows:
        tr_tbl = Table(box=box.SIMPLE, header_style="bold white",
                       title="현재 모델 임계값별 성능 (threshold_rows)")
        tr_tbl.add_column("threshold", justify="right", width=10)
        tr_tbl.add_column("coverage%", justify="right", width=10)
        tr_tbl.add_column("WR", justify="right", width=8)
        tr_tbl.add_column("WR 게이지", width=20)
        tr_tbl.add_column("n", justify="right", width=6)
        tr_tbl.add_column("net PnL(원)", justify="right", width=12)

        for row in threshold_rows:
            t = _sf(row.get("t", 0))
            n = int(row.get("n", 0))
            cov = _sf(row.get("cov", 0))
            wr = _sf(row.get("wr", 0))
            net = _sf(row.get("net", 0))
            color = "green" if wr >= 0.55 and n >= 5 else "dim"
            marker = " ◀ 추천" if abs(t - _sf(active.get("threshold", 0))) < 0.01 else ""
            tr_tbl.add_row(
                f"[{color}]{t:.2f}[/]",
                f"{cov:.1f}%",
                f"[{color}]{wr*100:.1f}%[/]",
                _gauge(wr, 0.3, 0.8, 16),
                str(n),
                f"[{'green' if net > 0 else 'red'}]{net:+,.0f}[/]{marker}",
            )
        console.print(tr_tbl)

    # ── 최근 승격/거부 이력 ──────────────────────────────────────
    promos = model_stats.get("recent_promotions", [])
    rejects = model_stats.get("recent_rejections", [])
    if promos or rejects:
        log_lines = []
        for p in promos:
            log_lines.append(f"  [green]✔ PROMOTED[/] {p[-100:]}")
        for r in rejects:
            log_lines.append(f"  [red]✗ REJECTED[/] {r[-100:]}")
        console.print(Panel("\n".join(log_lines[-6:]), title="최근 학습 결과", border_style="dim"))


def render_scenario_table(shadow_stats: dict):
    console.rule("[bold cyan]④ 시나리오별 Shadow 성과[/]", style="cyan")

    all_sc = shadow_stats.get("all", {})
    sc_7d = shadow_stats.get("7d", {})

    SC14_IDS = {"SC14_PRE_SPIKE_ENTRY", "SC14_PRE_SPIKE_ENTRY_T1", "SC14_PRE_SPIKE_ENTRY_W1"}
    PULLBACK_IDS = {"S4_LOW_MOMO", "SC01_SPIKE_PULLBACK"}
    SC10_IDS = {k for k in all_sc if "SC10" in k}

    def _group_table(title: str, ids: set, color: str):
        tbl = Table(
            box=box.ROUNDED, header_style=f"bold {color}",
            title=f"[bold {color}]{title}[/]", show_footer=False,
        )
        tbl.add_column("시나리오", style=color, width=32)
        tbl.add_column("전체 n", justify="right", width=7)
        tbl.add_column("전체 WR", justify="right", width=8)
        tbl.add_column("avgPnL", justify="right", width=9)
        tbl.add_column("7일 n", justify="right", width=7)
        tbl.add_column("7일 WR", justify="right", width=8)
        tbl.add_column("WR 게이지", width=22)
        tbl.add_column("상태", justify="center", width=8)

        match_ids = {k for k in all_sc if any(pid in k for pid in ids)} | (ids & all_sc.keys())
        if not match_ids:
            tbl.add_row("[dim]데이터 없음[/]", *["—"] * 7)
            console.print(tbl)
            return

        for sc_id in sorted(match_ids):
            a = all_sc.get(sc_id, {})
            d = sc_7d.get(sc_id, {})
            wr_all = a.get("wr", 0.0)
            wr_7d = d.get("wr", 0.0)
            avg_pnl = a.get("avg_pnl", 0.0)
            n_all = a.get("n", 0)
            n_7d = d.get("n", 0)

            # 상태 판정
            if n_all < 10:
                status = "[dim]데이터부족[/]"
            elif wr_all >= 0.45 and avg_pnl > 0:
                status = "[green]✔ 양호[/]"
            elif wr_all >= 0.35:
                status = "[yellow]△ 관찰[/]"
            else:
                status = "[red]✗ 부진[/]"

            tbl.add_row(
                sc_id,
                str(n_all),
                f"{wr_all*100:.1f}%",
                _pnl_color(avg_pnl * 100),
                str(n_7d),
                f"{wr_7d*100:.1f}%" if n_7d else "—",
                _gauge(wr_all, 0.25, 0.70, 18),
                status,
            )
        console.print(tbl)

    _group_table("SC14 Pre-Spike (실거래 진입 기준: WR≥40% & n≥100)", SC14_IDS, "magenta")
    _group_table("Pullback / S4 (메인 실거래 전략)", PULLBACK_IDS, "green")
    _group_table("SC10 MTF (Shadow 전용 — 실거래 중단)", SC10_IDS, "yellow")


def _build_raw_context(
    health: dict,
    model_stats: dict,
    shadow_stats: dict,
    trade_data: dict,
    model_history: list[dict],
) -> dict:
    """체이닝에 공통으로 쓰일 원시 데이터 딕셔너리 구성 (수치 사실만, 해석 없음)"""
    active = model_stats.get("active", {})
    sc14_model = model_stats.get("sc14", {})
    all_sc = shadow_stats.get("all", {})
    sc_7d = shadow_stats.get("7d", {})
    cfg = health.get("config", {})

    # AUC 이력 (최근 10건)
    auc_history = [
        {"ts": h["ts"][:16], "auc": round(h["auc"], 4), "n_train": h["n_train"]}
        for h in model_history[-10:] if h["auc"] > 0
    ]
    auc_direction = "하락" if len(auc_history) >= 2 and auc_history[-1]["auc"] < auc_history[-2]["auc"] else "상승"

    # 임계값별 성능 (threshold_rows 요약 — WR 높은 구간만)
    trows = active.get("threshold_rows", [])
    good_trows = [
        {"t": r["t"], "n": r["n"], "wr": round(_sf(r.get("wr", 0)), 3), "net": int(_sf(r.get("net", 0)))}
        for r in trows if _sf(r.get("wr", 0)) >= 0.5 and int(r.get("n", 0)) >= 3
    ]

    # 오늘 실거래 — shadow + reconciled 통합
    today_entries = trade_data.get("today_entries_raw", [])
    today_trades = trade_data.get("today_trades", [])
    shadow_closed = [t for t in today_trades if t.get("exit_price")]
    shadow_wins = [t for t in shadow_closed if t.get("win")]
    sl_hits = [t for t in shadow_closed if "sl" in str(t.get("exit_reason", "")).lower()]
    tp_hits = [t for t in shadow_closed if "tp" in str(t.get("exit_reason", "")).lower()]
    rec_with_pnl_ctx = [
        e for e in today_entries
        if e.get("_is_closed") and e.get("_pnl_pct") is not None
    ]
    rec_wins_ctx = [e for e in rec_with_pnl_ctx if e.get("_win") is True]
    closed = shadow_closed  # for compatibility below
    wins = shadow_wins
    total_pnl = sum(t.get("pnl_pct", 0) for t in shadow_closed) + sum(e["_pnl_pct"] for e in rec_with_pnl_ctx)
    total_closed_ctx = len(shadow_closed) + len(rec_with_pnl_ctx)
    total_wins_ctx = len(shadow_wins) + len(rec_wins_ctx)

    # 시나리오별 요약
    sc_summary = {}
    for sc_id, stat in all_sc.items():
        sc_summary[sc_id] = {
            "n_total": stat["n"],
            "wr_total": round(stat["wr"], 3),
            "avg_pnl_pct": round(stat["avg_pnl"] * 100, 3),
            "n_7d": sc_7d.get(sc_id, {}).get("n", 0),
            "wr_7d": round(sc_7d.get(sc_id, {}).get("wr", 0), 3),
        }

    # CT daemon 최근 결과
    recent_promos = model_stats.get("recent_promotions", [])
    recent_rejects = model_stats.get("recent_rejections", [])

    return {
        "date": TODAY_STR,
        "system": {
            "main_agent": health.get("main_agent", False),
            "shadow_trader": health.get("shadow_trader", False),
            "ct_daemon": health.get("ct_daemon", False),
            "total_trains": model_stats.get("total_trains", 0),
        },
        "active_params": {
            "ai_gate_threshold": cfg.get("ai_gate_threshold", "?"),
            "pullback_rule_score_min": cfg.get("pullback_rule_score_min", "?"),
            "segment_soft_block": cfg.get("segment_soft_block", "?"),
            "pullback_entry_pct_max": cfg.get("pullback_entry_pct_max", "?"),
            "blocked_scenarios": health.get("blocked_scenarios", []),
            "blocked_hours": health.get("blocked_hours", []),
        },
        "pullback_model": {
            "auc": active.get("auc", 0),
            "n_train": active.get("n_train", 0),
            "n_test": active.get("n_test", 0),
            "recommended_threshold": active.get("threshold"),
            "recommended_wr_pct": active.get("win_rate"),
            "recommended_n": active.get("rec_n"),
            "auc_trend_direction": auc_direction,
            "auc_history_10": auc_history,
            "high_wr_thresholds": good_trows,
            "model_kind": active.get("model_kind", "torch"),
        },
        "sc14_model": {
            "auc": sc14_model.get("auc", 0),
            "n_train": sc14_model.get("n_train", 0),
            "recommended_wr_pct": sc14_model.get("win_rate"),
        },
        "today_trades": {
            "entries": len(today_entries),
            "closed": total_closed_ctx,
            "wins": total_wins_ctx,
            "losses": total_closed_ctx - total_wins_ctx,
            "sl_hits": len(sl_hits),
            "tp_hits": len(tp_hits),
            "total_pnl_pct": round(total_pnl * 100, 4),
            "open_positions": len(today_entries) - total_closed_ctx,
        },
        "scenario_stats": sc_summary,
        "ct_recent_promotions": recent_promos[-2:],
        "ct_recent_rejections": recent_rejects[-2:],
    }


def _chain_call(client, model: str, system_msg: str, user_msg: str, max_tokens: int = 600, temp: float = 0.2) -> str:
    """단일 LLM 호출 헬퍼"""
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ],
        max_tokens=max_tokens,
        temperature=temp,
    )
    return resp.choices[0].message.content.strip()


def render_ai_insight(
    health: dict,
    model_stats: dict,
    shadow_stats: dict,
    trade_data: dict,
    model_history: list[dict],
    no_ai: bool,
):
    console.rule("[bold cyan]⑤ AI 인사이트 (프롬프트 체이닝)[/]", style="cyan")

    if no_ai:
        console.print("[dim]  --no-ai 옵션으로 LLM 인사이트 생략됨[/]")
        return ""

    # API 키 로드
    api_key = None
    env_file = ROOT_DIR / ".env"
    if env_file.exists():
        for ln in env_file.read_text().splitlines():
            if ln.upper().startswith("OPENAI_API_KEY="):
                api_key = ln.split("=", 1)[1].strip()
    api_key = api_key or os.environ.get("OPENAI_API_KEY") or os.environ.get("OpenAI_API_KEY")
    if not api_key:
        console.print("[yellow]  OPENAI_API_KEY 미설정 — 인사이트 생략[/]")
        return ""

    try:
        from openai import OpenAI
        from dotenv import load_dotenv
        load_dotenv(ROOT_DIR / ".env")
        client = OpenAI(api_key=api_key)
        MODEL = "gpt-4o-mini"

        # ── 원시 데이터 준비 ──────────────────────────────────────────────────
        ctx = _build_raw_context(health, model_stats, shadow_stats, trade_data, model_history)
        ctx_json = json.dumps(ctx, ensure_ascii=False, indent=2)

        # ════════════════════════════════════════════════════════════════════
        # CHAIN 1 — 데이터 팩트 추출 (해석 없이 수치 사실만 정리)
        # 목적: 이후 체인이 hallucination 없이 정확한 수치에 기반하도록 앵커링
        # ════════════════════════════════════════════════════════════════════
        console.print("[dim]  [1/4] 데이터 팩트 추출 중...[/]", end="\r")
        sys1 = (
            "당신은 알고리즘 트레이딩 시스템의 데이터 기록관입니다.\n"
            "입력된 JSON 데이터에서 수치 사실만을 추출해 불릿 목록으로 정리하세요.\n"
            "규칙:\n"
            "- 해석, 의견, 추천을 절대 포함하지 마세요.\n"
            "- 각 수치에 단위와 필드명을 명시하세요.\n"
            "- 'N/A' 또는 데이터 없는 항목은 '측정 불가'로 표기하세요.\n"
            "- 출력 형식: 카테고리 헤더 아래 수치 사실 불릿 목록."
        )
        user1 = (
            f"다음 트레이딩 에이전트 상태 데이터({ctx['date']})에서 수치 사실을 추출하세요:\n\n"
            f"{ctx_json}"
        )
        facts = _chain_call(client, MODEL, sys1, user1, max_tokens=700, temp=0.1)

        # ════════════════════════════════════════════════════════════════════
        # CHAIN 2 — 리스크 진단 (팩트 기반, 심각도 포함)
        # 목적: 팩트만을 입력으로 받아 감정/추측 없는 구조화된 리스크 분석
        # ════════════════════════════════════════════════════════════════════
        console.print("[dim]  [2/4] 리스크 진단 중...     [/]", end="\r")
        sys2 = (
            "당신은 퀀트 트레이딩 리스크 관리 전문가입니다.\n"
            "아래 '확인된 수치 팩트'만을 근거로 리스크를 진단하세요.\n"
            "규칙:\n"
            "- 팩트에 없는 내용을 추측하거나 만들어내지 마세요.\n"
            "- 리스크마다 심각도를 [🔴 긴급 / 🟡 주의 / 🟢 양호] 중 하나로 표기하세요.\n"
            "- 각 리스크에 '원인 수치 → 예상 영향 → 권장 대응' 순서로 작성하세요.\n"
            "- 최대 4개 리스크 항목. 각 항목은 3~5문장."
        )
        user2 = (
            "## 확인된 수치 팩트 (CHAIN 1 출력)\n"
            f"{facts}\n\n"
            "## 진단 대상 시스템\n"
            "- 업비트 코인 자동매매 에이전트 (Pullback S4 전략 + AI Gate)\n"
            "- 실험 전략: SC14 Pre-Spike (Shadow 검증 중)\n"
            "- AI 모델: Torch 신경망, 연속학습 (CT daemon)\n\n"
            "위 팩트 기반으로 현재 리스크를 진단하세요."
        )
        risks = _chain_call(client, MODEL, sys2, user2, max_tokens=800, temp=0.2)

        # ════════════════════════════════════════════════════════════════════
        # CHAIN 3 — 액션 플랜 생성 (팩트 + 리스크 기반, 구체적 파라미터 포함)
        # 목적: 리스크 진단 결과를 받아 실행 가능한 구체적 행동 계획 도출
        # ════════════════════════════════════════════════════════════════════
        console.print("[dim]  [3/4] 액션 플랜 생성 중...  [/]", end="\r")
        sys3 = (
            "당신은 알고리즘 트레이딩 운용 전략가입니다.\n"
            "팩트와 리스크 진단 결과를 토대로 구체적인 운용 액션을 수립하세요.\n"
            "규칙:\n"
            "- 각 액션은 '오늘 즉시 / 이번 주 / 다음 마일스톤' 3개 시간 지평으로 구분하세요.\n"
            "- 파라미터 변경 제안 시 현재값 → 제안값 형식으로 명시하세요.\n"
            "- 근거 없는 낙관론 금지. 데이터가 부정적이면 보수적 액션을 제안하세요.\n"
            "- 각 시간 지평당 1~2개 액션, 총 4~6개."
        )
        user3 = (
            "## 확인된 수치 팩트 (CHAIN 1)\n"
            f"{facts}\n\n"
            "## 리스크 진단 결과 (CHAIN 2)\n"
            f"{risks}\n\n"
            "## 현재 파라미터 (참고)\n"
            f"- ai_gate_threshold: {ctx['active_params']['ai_gate_threshold']}\n"
            f"- pullback_rule_score_min: {ctx['active_params']['pullback_rule_score_min']}\n"
            f"- segment_soft_block: {ctx['active_params']['segment_soft_block']}\n"
            f"- pullback_entry_pct_max: {ctx['active_params']['pullback_entry_pct_max']}\n"
            f"- 차단 시나리오: {ctx['active_params']['blocked_scenarios']}\n"
            f"- 차단 시간대: {ctx['active_params']['blocked_hours']}\n\n"
            "위 정보를 바탕으로 구체적 액션 플랜을 수립하세요."
        )
        actions = _chain_call(client, MODEL, sys3, user3, max_tokens=800, temp=0.2)

        # ════════════════════════════════════════════════════════════════════
        # CHAIN 4 — 최종 리포트 종합 (전문 보고서 형식)
        # 목적: 3개 체인 결과를 통합해 운용자가 읽기 쉬운 고품질 보고서 작성
        # ════════════════════════════════════════════════════════════════════
        console.print("[dim]  [4/4] 최종 리포트 종합 중...[/]", end="\r")
        sys4 = (
            "당신은 헤지펀드 수준의 퀀트 리포트 작성 전문가입니다.\n"
            "이전 분석 체인의 결과를 통합해 운용 담당자를 위한 일일 AI 인사이트 리포트를 작성하세요.\n"
            "규칙:\n"
            "- 반드시 한국어로 작성하세요.\n"
            "- 다음 구조를 정확히 따르세요:\n"
            "  ## 📊 오늘의 핵심 요약 (3~4문장)\n"
            "  ## ⚠️ 리스크 진단 (2~4개, 심각도 포함)\n"
            "  ## 🎯 오늘 즉시 액션\n"
            "  ## 📅 이번 주 운용 방향\n"
            "  ## 🔭 다음 마일스톤 (조건 + 목표)\n"
            "- 각 섹션은 충분히 상세하게 (총 600~900자 목표).\n"
            "- 수치를 구체적으로 인용하세요 (AUC 0.737, WR 72.7% 등).\n"
            "- 할루시네이션 방지: 팩트에 없는 내용은 절대 작성하지 마세요."
        )
        user4 = (
            f"## 분석 날짜: {ctx['date']}\n\n"
            "## CHAIN 1 — 수치 팩트\n"
            f"{facts}\n\n"
            "## CHAIN 2 — 리스크 진단\n"
            f"{risks}\n\n"
            "## CHAIN 3 — 액션 플랜\n"
            f"{actions}\n\n"
            "위 3개 분석을 통합해 최종 일일 AI 인사이트 리포트를 작성하세요."
        )
        final_report = _chain_call(client, MODEL, sys4, user4, max_tokens=1200, temp=0.3)

        # ── 터미널 출력 ──────────────────────────────────────────────────────
        console.print(" " * 50, end="\r")  # 진행 메시지 클리어

        # 중간 체인 결과 (접기 가능한 패널들)
        console.print(Panel(
            f"[dim]{facts}[/]",
            title="[dim]① CHAIN 1: 수치 팩트 추출[/]",
            border_style="dim",
        ))
        console.print(Panel(
            f"[white]{risks}[/]",
            title="[yellow]② CHAIN 2: 리스크 진단[/]",
            border_style="yellow",
        ))
        console.print(Panel(
            f"[white]{actions}[/]",
            title="[cyan]③ CHAIN 3: 액션 플랜[/]",
            border_style="cyan",
        ))
        console.print(Panel(
            f"[bold white]{final_report}[/]",
            title="[bold green]④ CHAIN 4: 최종 AI 인사이트 리포트[/]",
            border_style="bright_green",
            padding=(1, 2),
        ))
        return final_report

    except Exception as e:
        console.print(f"[red]  LLM 인사이트 실패: {e}[/]")
        import traceback
        console.print(f"[dim]{traceback.format_exc()}[/]")
        return ""


# ══════════════════════════════════════════════════════════════════════════════
#  3. AGENT_STATE.md 갱신 (기존 LTM 보존)
# ══════════════════════════════════════════════════════════════════════════════

def _load_ltm() -> dict:
    state_file = ROOT_DIR / "AGENT_STATE.md"
    if not state_file.exists():
        return {}
    content = state_file.read_text(encoding="utf-8")
    m = re.search(r"```json\s*<!-- LTM -->(.*?)```", content, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except Exception:
            pass
    return {}


def _save_agent_state(
    ltm: dict,
    model_stats: dict,
    model_history: list[dict],
    shadow_stats: dict,
    health: dict,
    trade_data: dict,
    ai_insight: str = "",
):
    """AGENT_STATE.md 재생성 (STM 최신화, LTM 보존)"""
    active = model_stats.get("active", {})
    sc14 = model_stats.get("sc14", {})
    cfg = health.get("config", {})

    # AUC 이력 업데이트
    auc_history = ltm.get("model_auc_history", [])
    if active.get("auc"):
        entry = {
            "date": TODAY_STR,
            "auc": active["auc"],
            "n_train": active.get("n_train", 0),
            "total_trains": model_stats.get("total_trains", 0),
        }
        auc_history = [a for a in auc_history if a.get("date") != TODAY_STR]
        auc_history.append(entry)
        ltm["model_auc_history"] = auc_history[-30:]

    # 일일 PnL 이력 업데이트 — shadow CSV 기반 + reconciled 통합
    today_trades = trade_data.get("today_trades", [])
    today_entries_raw = trade_data.get("today_entries_raw", [])
    shadow_closed = [t for t in today_trades if t.get("exit_price")]
    shadow_wins = [t for t in shadow_closed if t.get("win")]
    rec_with_pnl = [
        e for e in today_entries_raw
        if e.get("_is_closed") and e.get("_pnl_pct") is not None
    ]
    rec_wins = [e for e in rec_with_pnl if e.get("_win") is True]
    total_closed_for_state = len(shadow_closed) + len(rec_with_pnl)
    total_wins_for_state = len(shadow_wins) + len(rec_wins)
    total_pnl_for_state = sum(t["pnl_pct"] for t in shadow_closed) + sum(e["_pnl_pct"] for e in rec_with_pnl)
    pnl_history = ltm.get("weekly_pnl_history", [])
    today_pnl = {
        "date": TODAY_STR,
        "trades": total_closed_for_state,
        "win_rate": round(total_wins_for_state / total_closed_for_state, 4) if total_closed_for_state else 0.0,
        "total_pnl": round(total_pnl_for_state, 6),
    }
    pnl_history = [p for p in pnl_history if p.get("date") != TODAY_STR]
    pnl_history.append(today_pnl)
    ltm["weekly_pnl_history"] = pnl_history[-30:]

    # Shadow stats 요약
    all_sc = shadow_stats.get("all", {})
    sc14_summary = {k: {"n": v["n"], "wr": round(v["wr"], 3)} for k, v in all_sc.items() if "SC14" in k}
    pullback_summary = {k: {"n": v["n"], "wr": round(v["wr"], 3)} for k, v in all_sc.items() if k in ("S4_LOW_MOMO", "SC01_SPIKE_PULLBACK")}

    pnl_rows = "\n".join(
        f"| {p['date']} | {p['trades']}건 | {p['win_rate']*100:.1f}% | {p['total_pnl']*100:+.2f}% |"
        for p in pnl_history[-7:]
    ) or "| (데이터 없음) | | | |"

    auc_rows = "\n".join(
        f"| {a['date']} | {a['auc']:.4f} | {a['n_train']} | {a['total_trains']} |"
        for a in auc_history[-7:]
    ) or "| (데이터 없음) | | | |"

    sc14_md = "\n".join(
        f"| {k} | {v['n']} | {v['wr']*100:.1f}% |" for k, v in sc14_summary.items()
    ) or "| (없음) | | |"

    pullback_md = "\n".join(
        f"| {k} | {v['n']} | {v['wr']*100:.1f}% |" for k, v in pullback_summary.items()
    ) or "| (없음) | | |"

    ltm_json = json.dumps(ltm, ensure_ascii=False, indent=2)

    key_decisions = ltm.get("key_decisions", [])
    pending_tasks = ltm.get("pending_tasks", [])
    known_issues = ltm.get("known_issues", [])

    md = f"""# 🧠 AGENT_STATE — 트레이딩 에이전트 중앙 상태 파일
> **자동 생성**: {TS_STR}  |  매일 오전 8시 자동 갱신  |  이 파일을 Cursor에서 열고 "AGENT_STATE.md 기준으로 상황 파악해줘" 라고 하세요.

---

## 🔴 SHORT-TERM MEMORY (단기 기억)

### ⚡ 시스템 프로세스
| 프로세스 | 상태 | 파라미터 |
|---|---|---|
| Main Agent | {'🟢 실행중' if health.get('main_agent') else '🔴 중단'} | ai_gate={cfg.get('ai_gate_threshold','?')}, score_min={cfg.get('pullback_rule_score_min','?')} |
| Shadow Trader | {'🟢 실행중' if health.get('shadow_trader') else '🔴 중단'} | — |
| CT Daemon | {'🟢 실행중' if health.get('ct_daemon') else '🔴 중단'} | 총 {model_stats.get('total_trains','?')}회 학습 |

### 📅 최근 7일 일일 성과
| 날짜 | 거래 | 승률 | PnL |
|---|---|---|---|
{pnl_rows}

### 🤖 AI 모델 AUC 이력 (최근 7일)
| 날짜 | AUC | n_train | 총학습사이클 |
|---|---|---|---|
{auc_rows}

### 🔬 Shadow SC14 성과
| 시나리오 | n | WR |
|---|---|---|
{sc14_md}
> SC14 실거래 기준: WR ≥ 40%, n ≥ 100

### 🔬 Shadow Pullback 성과
| 시나리오 | n | WR |
|---|---|---|
{pullback_md}

---

## 💾 LONG-TERM MEMORY (장기 기억)

### 🎯 현재 전략
- 메인: S4_LOW_MOMO Pullback + AI Gate (threshold={cfg.get('ai_gate_threshold','?')})
- 실험: SC14 Pre-Spike (Shadow 검증 중)
- SC10: Shadow 전용 (실거래 비활성)
- 목표: Pullback AUC ≥ 0.85, SC14 WR ≥ 40% 후 실거래 도입

### 📌 주요 결정 이력
{chr(10).join('- ' + d for d in key_decisions) or '- (없음)'}

### 🔧 진행 중인 작업
{chr(10).join('- [ ] ' + t for t in pending_tasks) or '- (없음)'}

### ⚠️ 알려진 이슈
{chr(10).join('- ' + i for i in known_issues) or '- (없음)'}

---

## 🤖 AI 인사이트 (체이닝 분석 — {TODAY_STR})

{ai_insight if ai_insight else "_인사이트 없음 (--no-ai 또는 API 키 미설정)_"}

---

## 💡 세션 시작 프롬프트 (토큰 절약)
```
"AGENT_STATE.md 기준으로 오늘 상황 파악해줘"     ← 일반 브리핑
"SC14 진전됐어?"                                  ← 특정 질문
"모델 AUC 추세 보여줘"                            ← 모델 현황
```

---

<!-- LTM JSON -->
```json
<!-- LTM -->
{ltm_json}
```
"""

    state_file = ROOT_DIR / "AGENT_STATE.md"
    state_file.write_text(md, encoding="utf-8")


# ══════════════════════════════════════════════════════════════════════════════
#  메인
# ══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="트레이딩 에이전트 일일 대시보드")
    parser.add_argument("--no-ai", action="store_true", help="LLM 인사이트 생략 (빠름)")
    parser.add_argument("--today", action="store_true", help="오늘 거래 테이블만 출력")
    args = parser.parse_args()

    console.print()
    console.print(Align.center(
        Panel(
            f"[bold white]🤖 트레이딩 에이전트 일일 대시보드[/]\n[dim]{TS_STR}[/]",
            border_style="bright_blue",
            width=60,
        )
    ))
    console.print()

    # 데이터 수집
    health = collect_system_health()
    trade_data = collect_trades(lookback_days=30)
    model_stats = collect_model_stats()
    model_history = collect_model_history()
    shadow_stats = collect_shadow_stats()

    if args.today:
        render_today_trades(trade_data)
        return

    # 전체 렌더링
    render_system_status(health)
    console.print()
    render_today_trades(trade_data)
    console.print()
    render_model_status(model_stats, model_history)
    console.print()
    render_scenario_table(shadow_stats)
    console.print()
    ai_insight = render_ai_insight(health, model_stats, shadow_stats, trade_data, model_history, args.no_ai)
    console.print()

    # AGENT_STATE.md 갱신 (AI 인사이트 포함)
    ltm = _load_ltm()
    _save_agent_state(ltm, model_stats, model_history, shadow_stats, health, trade_data, ai_insight=ai_insight or "")
    console.print(f"[dim]  ✅ AGENT_STATE.md 갱신 완료[/]")
    console.print()


if __name__ == "__main__":
    main()
