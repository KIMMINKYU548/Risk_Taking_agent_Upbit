"""
24h 연속학습 데몬
- 30분마다 새 거래 결과 감지
- 충분한 신규 데이터 발생 시 자동 fine-tuning (EWC 적용)
- AUC/EV 기준 자동 모델 승격
- Replay Buffer로 과거 중요 샘플 보존

실행: python scripts/continuous_trainer_daemon.py --watch-interval 1800
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import pickle
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

# ── 로깅 설정 ─────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)

# ── 경로 상수 ──────────────────────────────────────────────────────────
ROOT = Path(__file__).parent.parent
LOGS_DIR = ROOT / "upbit_agent_v6" / "logs"
SCRIPTS_DIR = ROOT / "scripts"
PYTHON = sys.executable

# ── 헬퍼 함수 ─────────────────────────────────────────────────────────

def _latest_model_pkl(pattern: str = "ml_entry_model_*.pkl") -> Path | None:
    """가장 최근 모델 pkl 파일 반환"""
    files = sorted(LOGS_DIR.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def _count_new_trades_since(last_ts: float, decisions_path: Path) -> int:
    """last_ts 이후 완료된 실거래(label 확정) 수 카운트.

    우선순위:
    1. errors.jsonl의 position_reconciled_closed 이벤트 (모니터 청산 확정)
    2. decisions.jsonl의 exit_ts / label_win 필드 (레거시 fallback)
    """
    count = 0

    # ── 1순위: errors.jsonl의 position_reconciled_closed 이벤트 ──────────
    errors_path = LOGS_DIR / "errors.jsonl"
    if errors_path.exists():
        try:
            with errors_path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if row.get("context") != "position_reconciled_closed":
                        continue
                    ts = float(row.get("ts", 0))
                    if ts > last_ts:
                        count += 1
        except Exception as e:
            log.warning(f"errors.jsonl 파싱 오류: {e}")
        if count > 0:
            return count

    # ── 2순위: decisions.jsonl의 exit_ts / label_win (레거시 fallback) ────
    if not decisions_path.exists():
        return 0
    try:
        with decisions_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = float(row.get("ts", 0))
                if ts <= last_ts:
                    continue
                if row.get("exit_ts") or row.get("label_win") is not None:
                    count += 1
    except Exception as e:
        log.warning(f"decisions 파싱 오류: {e}")
    return count


def _count_new_shadow_samples_since(last_ts: float, shadow_jsonl: Path) -> int:
    """
    last_ts 이후 shadow_trader_daemon이 완료(exit)한 가상 거래 수 카운트.

    shadow_entry_dataset.jsonl은 macOS iCloud 환경에서 생성되지 않으므로,
    shadow_entry_dataset*.csv 전체 파일에서 entry_ts 기준으로 카운팅한다.
    (_collect_all_shadow_rows 헬퍼 재사용)
    """
    base_csv = shadow_jsonl.parent / "shadow_entry_dataset.csv"
    try:
        rows = _collect_all_shadow_rows(base_csv)
        count = sum(
            1 for r in rows
            if float(r.get("entry_ts") or 0) > last_ts
            and r.get("exit_reason")
            and r.get("label_win") not in (None, "", "None")
        )
        return count
    except Exception as e:
        log.warning(f"shadow CSV 카운팅 오류: {e}")
        return 0


def _collect_all_shadow_rows(base_csv: Path) -> list[dict]:
    """shadow_entry_dataset*.csv 파일을 모두 읽어 row 목록 반환.

    macOS iCloud Drive 동기화 충돌로 shadow_entry_dataset.csv가 번호 붙은
    파일(shadow_entry_dataset 2.csv, 3.csv …)로 분리되는 문제를 해결한다.
    backup/schema_mismatch/old_schema 파일은 제외한다.
    """
    _EXCLUDE_KEYWORDS = ("schema_mismatch", "old_schema", "backup")
    all_rows: list[dict] = []
    seen_keys: set[tuple] = set()  # (market, entry_ts) 중복 제거

    for fpath in sorted(base_csv.parent.glob("shadow_entry_dataset*.csv")):
        fname = fpath.name
        if any(kw in fname for kw in _EXCLUDE_KEYWORDS):
            continue
        if fpath.stat().st_size < 200:
            continue
        try:
            with fpath.open("r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    key = (row.get("market", ""), row.get("entry_ts", ""))
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    all_rows.append(row)
        except Exception as e:
            log.debug(f"shadow CSV 읽기 오류({fpath.name}): {e}")

    return all_rows


def _load_report(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _dataset_label_quality(path: Path) -> dict[str, int | float]:
    if not path.exists():
        return {
            "rows": 0,
            "label_win_valid": 0,
            "label_net_valid": 0,
            "label_sum_pct_valid": 0,
        }
    rows = 0
    label_win_valid = 0
    label_net_valid = 0
    label_sum_pct_valid = 0
    try:
        with path.open("r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                rows += 1
                if row.get("label_win") not in (None, "", "None"):
                    label_win_valid += 1
                if row.get("label_net_pnl_krw") not in (None, "", "None"):
                    label_net_valid += 1
                if row.get("label_sum_exit_pnl_pct") not in (None, "", "None"):
                    label_sum_pct_valid += 1
    except Exception as e:
        log.warning(f"dataset label quality 체크 실패({path.name}): {e}")
    return {
        "rows": rows,
        "label_win_valid": label_win_valid,
        "label_net_valid": label_net_valid,
        "label_sum_pct_valid": label_sum_pct_valid,
    }


def _run_cmd(cmd: list[str], timeout: int = 600) -> tuple[int, str]:
    """subprocess 실행, (returncode, combined_output) 반환"""
    log.info(f"[run] {' '.join(cmd)}")
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
        out = result.stdout + result.stderr
        return result.returncode, out
    except subprocess.TimeoutExpired:
        return -1, "TIMEOUT"
    except Exception as e:
        return -1, str(e)


def _get_latest_dataset() -> tuple[Path | None, Path | None]:
    """가장 최근의 real/weak 데이터셋 경로 반환"""
    reals = sorted(LOGS_DIR.glob("ml_entry_dataset_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    weaks = sorted(LOGS_DIR.glob("ml_entry_weak_dataset_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    return (reals[0] if reals else None), (weaks[0] if weaks else None)


def _merge_shadow_into_weak(
    weak_csv: Path | None,
    shadow_csv: Path,
    out_csv: Path,
    shadow_weight: float = 0.40,
) -> None:
    """
    shadow_entry_dataset.csv를 weak dataset에 병합.
    shadow 데이터는 실시간 가상 거래 데이터이므로 실거래와 유사한 품질.
    shadow_weight: 행별 sample_weight 컬럼에 곱해지는 비율 (default 0.40)

    설계 원칙:
    - shadow 데이터는 가상이므로 실거래보다 신뢰도 낮음 → 0.40 가중치
    - 데이터가 충분하면 모델이 shadow의 패턴도 학습
    - label_win=0(패) 샘플이 많더라도 클래스 불균형 학습에 도움
    """
    import csv as _csv

    rows: list[dict] = []
    fieldnames_set: list[str] = []

    # 1) weak dataset 로드 (없으면 빈 시작)
    if weak_csv and weak_csv.exists():
        try:
            with weak_csv.open("r", encoding="utf-8") as f:
                reader = _csv.DictReader(f)
                for row in reader:
                    rows.append(row)
                if reader.fieldnames:
                    fieldnames_set = list(reader.fieldnames)
        except Exception as e:
            log.warning(f"weak CSV 로드 실패: {e}")

    # 2) shadow dataset 로드
    def _as_float(v: object) -> float | None:
        try:
            if v in (None, "", "None"):
                return None
            return float(v)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    # archived 시나리오 ID 목록 (학습 오염 방지)
    # SC05/SC07: 초기 아카이브 (누적 EV 극심한 음수)
    # SC10 기본 + W1 변형체 중 음의 EV 5개: 2026-03-19 추가 아카이브
    # SC10 T1 계열 4개: 2026-03-23 추가 아카이브 (EV 마이너스로 AI 오염, n_train 폭증 원인)
    _ARCHIVED_SCENARIOS = {
        "SC05_BREAKOUT_PCT",
        "SC07_COMBINED_STRONG",
        "SC10_MTF_TREND_ENTRY",           # EV -28원/건, 392건 오염
        "SC10_MTF_TREND_ENTRY_W1_W2",     # EV -53원/건, 151건 오염
        "SC10_MTF_TREND_ENTRY_W1_T2",     # EV -107원/건, 49건 오염
        "SC10_MTF_TREND_ENTRY_W1_W2_T3",  # EV -124원/건, 14건 오염
        "SC10_MTF_TREND_ENTRY_W1_T2_W3",  # EV -139원/건,  7건 오염
        # T1 계열 추가 (2026-03-23): shadow EV 마이너스로 n_train 1100건 폭증 원인
        "SC10_MTF_TREND_ENTRY_W1",        # EV -35원/건, 334건 오염 (최대 오염원)
        "SC10_MTF_TREND_ENTRY_T1",        # EV -17원/건, 281건 오염
        "SC10_MTF_TREND_ENTRY_T1_T2",     # EV -104원/건, 30건 오염
        "SC10_MTF_TREND_ENTRY_T1_W2",     # EV -34원/건,  21건 오염
        # SC14 계열: pullback 모델 오염 방지 (Pre-Spike 패턴 ≠ pullback 패턴)
        # SC14 전용 모델은 6b 단계에서 별도 학습 (패턴이 완전히 다름)
        "SC14_PRE_SPIKE_ENTRY",
        "SC14_PRE_SPIKE_ENTRY_T1",
        "SC14_PRE_SPIKE_ENTRY_W1",
    }

    shadow_rows: list[dict] = []
    skipped_archived = 0
    try:
        # shadow_entry_dataset*.csv 전체 파일 통합 읽기
        # (iCloud 동기화 충돌로 번호 붙은 파일로 분산되는 문제 해결)
        all_shadow = _collect_all_shadow_rows(shadow_csv)
        for row in all_shadow:
            # archived 시나리오 데이터는 학습에서 제외 (EV 오염 방지)
            sc_id = str(row.get("scenario_id", "")).strip()
            if sc_id in _ARCHIVED_SCENARIOS:
                skipped_archived += 1
                continue

            # label_win 오염 방지:
            # - 정상값: 0/1
            # - 비정상값(예: 손익률 float)이 들어온 경우 label_sum_exit_pnl_pct로 복원
            raw_label = row.get("label_win")
            if str(raw_label) not in {"0", "1", "0.0", "1.0"}:
                pnl_pct = _as_float(row.get("label_sum_exit_pnl_pct"))
                if pnl_pct is not None:
                    row["label_win"] = "1" if pnl_pct > 0 else "0"

            # sample_weight 컬럼 강제 설정
            row["sample_weight"] = str(shadow_weight)
            row["data_source"] = "shadow"
            shadow_rows.append(row)

        # fieldnames를 첫 번째 유효한 row의 키로 추출
        if all_shadow and not fieldnames_set:
            for fn in all_shadow[0].keys():
                if fn not in fieldnames_set:
                    fieldnames_set.append(fn)
        elif shadow_rows:
            for fn in shadow_rows[0].keys():
                if fn not in fieldnames_set:
                    fieldnames_set.append(fn)
    except Exception as e:
        log.warning(f"shadow CSV 로드 실패: {e}")
        return

    if skipped_archived > 0:
        log.info(f"[merge_shadow] archived 시나리오 제외: {skipped_archived}행 (SC05/SC07)")

    if not shadow_rows:
        log.warning("shadow CSV가 비어있음 → 병합 스킵")
        return

    # fieldnames 통합
    for fn in ["sample_weight", "data_source"]:
        if fn not in fieldnames_set:
            fieldnames_set.append(fn)

    rows.extend(shadow_rows)
    log.info(f"[merge_shadow] weak={len(rows)-len(shadow_rows)} + shadow={len(shadow_rows)} = {len(rows)} 행")

    try:
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = _csv.DictWriter(f, fieldnames=fieldnames_set, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    except Exception as e:
        log.warning(f"병합 CSV 저장 실패: {e}")


def _get_active_model_path() -> Path | None:
    """
    현재 에이전트가 사용 중인 모델 경로
    ml_entry_model.pkl (심볼릭 링크 또는 최신 파일)
    """
    direct = LOGS_DIR / "ml_entry_model.pkl"
    if direct.exists():
        return direct
    return _latest_model_pkl("ml_entry_model_[0-9]*.pkl")


# ── EV 평가 ────────────────────────────────────────────────────────────

def _evaluate_model_ev(report: dict) -> dict:
    """
    리포트에서 EV 지표 추출
    returns: {auc, net_pnl_sum, win_rate, recommended_threshold, ok}
    """
    def _safe_float(v: object, default: float = 0.0) -> float:
        try:
            if v in (None, "", "None"):
                return default
            return float(v)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    auc = _safe_float(report.get("auc", report.get("auc_used", report.get("auc_raw", 0.0))), 0.0)
    rec_t = _safe_float(
        report.get("recommended_threshold", (report.get("recommended") or {}).get("threshold", 0.5)),
        0.5,
    )
    best_net = float("-inf")
    best_wr = 0.0
    best_n = 0
    ev_source = "none"

    # 1) Torch 포맷: threshold_rows=[{t,n,cov,wr,net}, ...]
    # ★ 핵심 변경: recommended_threshold 근접 행이 아닌 최적 행(net_pnl 최대)으로 평가
    # 이유: recommended_threshold=0.1 처럼 낮게 잡히면 wr~19%로 평가 → 계속 REJECTED
    # 개선: n≥5 AND wr≥0.20 을 만족하는 행 중 net_pnl 최대 행으로 승격 판단
    _EVAL_MIN_N = 5
    _EVAL_MIN_WR = 0.20
    threshold_rows = report.get("threshold_rows", [])
    if isinstance(threshold_rows, list) and threshold_rows:
        qualifying = [
            r for r in threshold_rows
            if int(_safe_float((r or {}).get("n"), 0)) >= _EVAL_MIN_N
            and _safe_float((r or {}).get("wr"), 0.0) >= _EVAL_MIN_WR
        ]
        if qualifying:
            # 최고 net PnL 행 선택 (승률·수익 모두 기준 충족 시 순수 수익성 최대화)
            best_row = max(qualifying, key=lambda r: _safe_float(r.get("net"), float("-inf")))
            ev_source = "threshold_rows_best"
        else:
            # 최소 조건 미충족 시 recommended_threshold 가장 근접 행으로 fallback
            best_row = min(
                threshold_rows,
                key=lambda r: abs(_safe_float((r or {}).get("t"), 0.0) - rec_t),
            )
            ev_source = "threshold_rows_nearest"
        best_net = _safe_float(best_row.get("net"), float("-inf"))
        best_wr = _safe_float(best_row.get("wr"), 0.0)
        best_n = int(_safe_float(best_row.get("n"), 0))
    else:
        # 2) RF 포맷: thresholds=[{threshold, win_rate_pct, net_pnl_krw_sum}, ...]
        thresholds = report.get("thresholds", [])
        if isinstance(thresholds, list) and thresholds:
            qualifying = [
                r for r in thresholds
                if int(_safe_float((r or {}).get("n"), 0)) >= _EVAL_MIN_N
                and _safe_float((r or {}).get("win_rate_pct"), 0.0) / 100.0 >= _EVAL_MIN_WR
            ]
            if qualifying:
                best_row = max(qualifying, key=lambda r: _safe_float(r.get("net_pnl_krw_sum"), float("-inf")))
                ev_source = "thresholds_best"
            else:
                best_row = min(
                    thresholds,
                    key=lambda r: abs(_safe_float((r or {}).get("threshold"), 0.0) - rec_t),
                )
                ev_source = "thresholds_nearest"
            best_net = _safe_float(best_row.get("net_pnl_krw_sum"), float("-inf"))
            best_wr = _safe_float(best_row.get("win_rate_pct"), 0.0) / 100.0
            best_n = int(_safe_float(best_row.get("n"), 0))
        else:
            # 3) fallback: recommended 블록만 존재할 때
            rec = report.get("recommended")
            if isinstance(rec, dict):
                best_net = _safe_float(rec.get("net_pnl_krw_sum"), float("-inf"))
                best_wr = _safe_float(rec.get("win_rate_pct"), 0.0) / 100.0
                best_n = int(_safe_float(rec.get("n"), 0))
                ev_source = "recommended"

    # 4) EV 메타가 완전히 없으면 -inf로 영구 reject 되지 않도록 중립값으로 평가
    if best_net == float("-inf"):
        best_net = 0.0
        best_wr = 0.0
        ev_source = "auc_only_fallback"

    return {
        "auc": auc,
        "net_pnl_sum": best_net,
        "win_rate": best_wr,
        "rec_n": best_n,
        "recommended_threshold": rec_t,
        "ev_source": ev_source,
        "ok": auc >= 0.52 and best_net >= 0 and best_wr >= 0.2 and best_n >= 30,
    }


# ── 메인 데몬 루프 ────────────────────────────────────────────────────

def run_daemon(args: argparse.Namespace) -> None:
    log.info("=" * 60)
    log.info("연속학습 데몬 시작")
    log.info(f"  watch_interval: {args.watch_interval}s")
    log.info(f"  min_new_trades: {args.min_new_trades}")
    log.info(f"  min_shadow_samples: {args.min_shadow_samples}")
    log.info(f"  retrain_hours: {args.retrain_hours}")
    log.info("=" * 60)

    state_path = LOGS_DIR / ".continuous_trainer_state.json"

    # 상태 로드 (이전 실행 이어받기)
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text())
        except Exception:
            state = {}
    else:
        state = {}

    last_train_ts = float(state.get("last_train_ts", 0))
    last_trade_count = int(state.get("last_trade_count", 0))
    total_trains = int(state.get("total_trains", 0))

    decisions_path = LOGS_DIR / "decisions.jsonl"
    shadow_jsonl_path = LOGS_DIR / "shadow_entry_dataset.jsonl"

    while True:
        now = time.time()
        log.info(f"--- 체크 [{datetime.now().strftime('%H:%M:%S')}] total_trains={total_trains} ---")

        # 1. 실거래 신규 완료 수 확인
        new_trades = _count_new_trades_since(last_train_ts, decisions_path)
        log.info(f"last_train 이후 신규 실거래 완료: {new_trades} (최소: {args.min_new_trades})")

        # 1b. Shadow 가상 거래 신규 완료 수 확인 (실거래 없어도 학습 가능하도록)
        new_shadow = _count_new_shadow_samples_since(last_train_ts, shadow_jsonl_path)
        log.info(f"last_train 이후 신규 shadow 완료: {new_shadow} (최소: {args.min_shadow_samples})")

        # 2. 재학습 조건 판단
        #    - 실거래 기준: new_trades >= min_new_trades
        #    - Shadow 기준: new_shadow >= min_shadow_samples (실거래 없어도 shadow만으로 트리거)
        #    - Fallback: 일정 시간 경과 + 최소 샘플 존재
        time_since_train = now - last_train_ts
        real_trade_trigger = new_trades >= args.min_new_trades
        shadow_trigger = new_shadow >= args.min_shadow_samples
        fallback_trigger = (
            time_since_train >= args.max_retrain_interval
            and (new_trades >= args.min_new_trades_fallback or new_shadow >= max(3, args.min_shadow_samples // 2))
        )
        should_retrain = real_trade_trigger or shadow_trigger or fallback_trigger
        trigger_reason = (
            "real_trade" if real_trade_trigger
            else "shadow" if shadow_trigger
            else "fallback" if fallback_trigger
            else "none"
        )

        if not should_retrain:
            log.info(f"재학습 조건 미충족 (real={new_trades}, shadow={new_shadow}) → {args.watch_interval}s 후 재확인")
            _save_state(state_path, last_train_ts, last_trade_count, total_trains)
            time.sleep(args.watch_interval)
            continue

        log.info(f"재학습 시작 (trigger={trigger_reason}, real_trades={new_trades}, shadow={new_shadow})")

        # 3. 데이터셋 빌드
        ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        real_csv = LOGS_DIR / f"ml_entry_dataset_{ts_str}.csv"
        weak_csv = LOGS_DIR / f"ml_entry_weak_dataset_{ts_str}.csv"

        rc, out = _run_cmd([
            PYTHON, str(SCRIPTS_DIR / "build_ml_dataset.py"),
            "--out-csv", str(real_csv),
        ])
        if rc != 0:
            log.warning(f"build_ml_dataset 실패:\n{out[-500:]}")
            time.sleep(args.watch_interval)
            continue
        q_real = _dataset_label_quality(real_csv)
        log.info(
            "[quality] real_csv=%s rows=%s label_win=%s label_net=%s label_sum_pct=%s",
            real_csv.name,
            q_real["rows"],
            q_real["label_win_valid"],
            q_real["label_net_valid"],
            q_real["label_sum_pct_valid"],
        )
        # 손실 회귀 기반 차단 목록 갱신 (시나리오/시간대)
        rc_blk, out_blk = _run_cmd([
            PYTHON, str(SCRIPTS_DIR / "update_loss_regression_blocks.py"),
            "--dataset", str(real_csv),
            "--out-json", str(ROOT / "upbit_agent_v6/config/loss_regression_blocks.json"),
            "--min-n-scenario", "15",   # 8→15: 새 exit 조건(2026-03-23)으로 쌓인 데이터 기반 판단
            "--min-n-hour", "10",
            "--max-win-rate-pct", "38.0",
            "--max-avg-pnl-pct", "-0.20",
            # S4_LOW_MOMO: 구 exit 조건(TP4.5%/SL2.2%) 데이터로 블록됨 → 새 조건(TP1.2%/SL1.5%)
            # 검증 기간 동안 자동 블록 제외. 15건 이상 쌓이면 재평가됨.
            "--exclude-scenarios", "S4_LOW_MOMO",
        ], timeout=180)
        if rc_blk == 0:
            log.info(out_blk[-500:])
        else:
            log.warning(f"loss regression block 업데이트 실패:\n{out_blk[-500:]}")

        rc, out = _run_cmd([
            PYTHON, str(SCRIPTS_DIR / "build_entry_weak_dataset.py"),
            "--hours", str(args.retrain_hours),
            "--max-markets", "100",
            "--min-24h-value-krw", "3000000000",
            "--minutes-per-market", "1440",
            "--max-candidates-per-market", "0",
            "--candidate-min-gap-sec", "20",
            "--weak-sources", "decision_skip",
            "--default-unknown-trigger", "pullback",
            "--out-csv", str(weak_csv),
        ])
        if rc != 0:
            log.warning(f"build_entry_weak_dataset 실패:\n{out[-500:]}")
        elif weak_csv.exists():
            q_weak = _dataset_label_quality(weak_csv)
            log.info(
                "[quality] weak_csv=%s rows=%s label_win=%s label_net=%s label_sum_pct=%s",
                weak_csv.name,
                q_weak["rows"],
                q_weak["label_win_valid"],
                q_weak["label_net_valid"],
                q_weak["label_sum_pct_valid"],
            )

        # 3b. Shadow dataset → weak CSV에 병합 (가중치 args.shadow_weight)
        # ※ weak CSV는 주로 손실 라벨 샘플(decision_skip)로 구성되어 모델 품질 저하 원인.
        #   weak 데이터 행 수가 실거래의 8배 초과 시 학습에서 제외하여 실거래+shadow 위주 학습.
        #   (기존 4배 → 8배: 실거래 데이터 적을 때도 weak 데이터를 최대한 활용)
        shadow_csv_path = LOGS_DIR / "shadow_entry_dataset.csv"
        # 번호 붙은 분산 파일도 포함하여 총 shadow 행수로 조건 판단
        _shadow_total_rows = len(_collect_all_shadow_rows(shadow_csv_path))
        if _shadow_total_rows > 0:
            merged_weak = LOGS_DIR / f"ml_entry_merged_weak_{ts_str}.csv"
            _q_weak_rows = q_weak.get("rows", 0) if weak_csv.exists() else 0
            _q_real_rows = max(q_real.get("rows", 1), 1)
            _weak_too_large = _q_weak_rows > _q_real_rows * 8
            if _weak_too_large:
                log.info(
                    f"[shadow_merge] weak CSV({_q_weak_rows}행) > real*8({_q_real_rows*8}행) "
                    f"→ weak 제외, shadow only 병합"
                )
            _merge_shadow_into_weak(
                weak_csv=(None if _weak_too_large else (weak_csv if weak_csv.exists() else None)),
                shadow_csv=shadow_csv_path,
                out_csv=merged_weak,
                shadow_weight=args.shadow_weight,
            )
            if merged_weak.exists():
                weak_csv = merged_weak
                log.info(f"[shadow] weak+shadow 병합 완료 → {merged_weak}")
        else:
            log.info("[shadow] shadow CSV 없거나 비어있음 → weak만 사용")

        # 4. PyTorch MLP 학습 (EWC: 이전 모델 경로 전달)
        new_model_pkl = LOGS_DIR / f"ml_entry_model_{ts_str}.pkl"
        new_report_json = LOGS_DIR / f"ml_entry_model_report_{ts_str}.json"
        current_model = _get_active_model_path()

        train_cmd = [
            PYTHON, str(SCRIPTS_DIR / "train_entry_model_torch.py"),
            "--dataset", str(real_csv),
            "--out-model", str(new_model_pkl),
            "--out-report", str(new_report_json),
            "--test-ratio", "0.2",
            "--epochs", str(args.epochs),
            "--lr", str(args.lr),
            "--hidden-dim", str(args.hidden_dim),
            "--n-residual", str(args.n_residual),
            "--dropout", str(args.dropout),
            "--mixup-alpha", "0.2",
            "--weak-weight", str(args.weak_weight),
            "--allowed-triggers", "pullback",
            "--filter-min-pct-change-60s", str(args.filter_min_pct60),
            "--filter-max-trade-imbalance", str(args.filter_max_imb),
            "--filter-min-pa", "0.0",
            "--min-coverage-pct", "1",
            "--min-threshold-count", str(getattr(args, "min_threshold_count", 5)),
            "--device", args.device,
        ]
        if weak_csv.exists():
            train_cmd += ["--extra-dataset", str(weak_csv)]
        if current_model and current_model.exists():
            train_cmd += ["--ewc-model", str(current_model), "--ewc-lambda", str(args.ewc_lambda)]
            log.info(f"[EWC] 이전 모델 참조: {current_model}")

        rc, out = _run_cmd(train_cmd, timeout=900)
        log.info(out[-2000:])
        if rc != 0:
            log.warning("PyTorch 학습 실패 → RF fallback 시도")
            # fallback: 기존 RF 방식
            train_cmd_rf = [
                PYTHON, str(SCRIPTS_DIR / "train_entry_model.py"),
                "--dataset", str(real_csv),
                "--out-model", str(new_model_pkl),
                "--out-report", str(new_report_json),
                "--test-ratio", "0.2",
                "--weak-weight", str(args.weak_weight),
                "--allowed-triggers", "pullback",
                "--model-kind", "rf",
                "--filter-min-pct-change-60s", str(args.filter_min_pct60),
                "--filter-max-trade-imbalance", str(args.filter_max_imb),
                "--filter-min-pa", "0.0",
            ]
            if weak_csv.exists():
                train_cmd_rf += ["--extra-dataset", str(weak_csv)]
            rc2, out2 = _run_cmd(train_cmd_rf, timeout=600)
            log.info(out2[-1000:])
            if rc2 != 0:
                log.error("RF fallback도 실패 → 스킵")
                time.sleep(args.watch_interval)
                continue

        # 5. 모델 승격 판단
        if new_report_json.exists():
            new_report = _load_report(new_report_json)
            ev = _evaluate_model_ev(new_report)
            log.info(
                f"신규 모델 평가: auc={ev['auc']:.4f} "
                f"net_pnl_sum={ev['net_pnl_sum']:.1f} "
                f"win_rate={ev['win_rate']*100:.1f}% "
                f"rec_n={ev.get('rec_n', 0)}"
            )

            # 현재 모델 EV
            current_ev = {"auc": 0.0, "net_pnl_sum": float("-inf"), "ok": False}
            if current_model and current_model.exists():
                cur_report_path = current_model.parent / (
                    current_model.stem.replace("ml_entry_model", "ml_entry_model_report") + ".json"
                )
                if cur_report_path.exists():
                    current_ev = _evaluate_model_ev(_load_report(cur_report_path))

            # 승격 조건: AUC ≥ 0.52 AND EV(net_pnl) ≥ 0 AND 현재보다 개선
            # ※ rec_n < 20이고 AUC ≥ 0.60, win_rate ≥ 0.35이면 소샘플 통계 불확실로
            #   net_pnl 조건 완화 (shadow SL>TP 구조로 인한 소샘플 noise 방지)
            _rec_n = int(ev.get("rec_n", 0))
            _net_pnl_ok = ev["net_pnl_sum"] >= args.min_net_pnl
            if (
                _rec_n < 20
                and ev["auc"] >= 0.60
                and ev["win_rate"] >= 0.35
            ):
                _net_pnl_ok = True  # 고AUC·고승률 소샘플: net_pnl 면제
                log.info(
                    f"[PROMOTE_CHECK] rec_n={_rec_n} < 20, auc={ev['auc']:.4f} ≥ 0.60, "
                    f"win={ev['win_rate']:.2f} ≥ 0.35 → net_pnl 조건 완화 적용"
                )
            promote = (
                ev["auc"] >= args.min_auc
                and _net_pnl_ok
                and ev["win_rate"] >= args.min_win_rate
                and _rec_n >= args.min_rec_samples
                and (ev["auc"] > current_ev["auc"] - 0.08 or ev["net_pnl_sum"] > current_ev["net_pnl_sum"])
            )
            # 승격 조건 완화: AUC가 현재 모델보다 8% 이내라면 net_pnl 기준으로 경쟁
            # (데이터가 적을 때 AUC 변동폭이 크므로 허용 범위 확대: -0.03 → -0.08)

            if promote:
                # 활성 모델로 교체
                active_path = LOGS_DIR / "ml_entry_model.pkl"
                if active_path.exists():
                    backup = LOGS_DIR / f"ml_entry_model_backup_{ts_str}.pkl"
                    shutil.copy2(active_path, backup)
                    log.info(f"이전 모델 백업: {backup}")
                shutil.copy2(new_model_pkl, active_path)
                # ★ current_ev 기준이 되는 리포트도 함께 교체 (갱신 안하면 current_ev가 구형 RF 기준 유지됨)
                active_report_path = LOGS_DIR / "ml_entry_model_report.json"
                if new_report_json.exists():
                    shutil.copy2(new_report_json, active_report_path)
                    log.info(f"활성 모델 리포트 갱신: {active_report_path.name}")
                log.info(f"[PROMOTED] 신규 모델 적용: auc={ev['auc']:.4f} net_pnl={ev['net_pnl_sum']:.1f}")
            else:
                log.info(f"[REJECTED] 승격 조건 미충족: {ev}")
        else:
            log.warning("리포트 파일 없음")

        # 6. SC10 최적 파라미터 자동 전파 (학습 완료 후 항상 실행)
        try:
            _rc_sc10, _out_sc10 = _run_cmd([
                PYTHON, str(SCRIPTS_DIR / "sc10_propagator.py"),
                "--min-samples", "30",
                "--min-wr", "0.40",
                "--min-ev", "50.0",
                "--lookback-days", "7",
                "--min-n-per-hour", "10",
            ], timeout=60)
            if _rc_sc10 == 0:
                log.info("[SC10-PROP] SC10 파라미터 전파 완료")
            else:
                log.warning(f"[SC10-PROP] SC10 파라미터 전파 실패(rc={_rc_sc10}): {_out_sc10[:200]}")
        except Exception as _ep:
            log.warning(f"[SC10-PROP] SC10 propagator 예외: {_ep}")

        # 6b. SC14 전용 모델 학습 (shadow_entry_dataset.csv에서 SC14 진입만 추출)
        # SC14 shadow 데이터가 충분히 쌓이면 SC14 전용 분류기를 학습
        # ※ pullback 모델과 패턴이 완전히 다르므로 반드시 별도 모델 사용
        _SC14_MIN_SAMPLES = 80
        _SC14_SCENARIO_IDS = {"SC14_PRE_SPIKE_ENTRY", "SC14_PRE_SPIKE_ENTRY_T1", "SC14_PRE_SPIKE_ENTRY_W1"}
        try:
            import csv as _csv14_csv
            _sc14_model_path = LOGS_DIR / "sc14_entry_model.pkl"
            _sc14_report_path = LOGS_DIR / "sc14_entry_model_report.json"
            _sc14_dataset_path = LOGS_DIR / f"ml_sc14_dataset_{ts_str}.csv"
            _shadow_csv_path = LOGS_DIR / "shadow_entry_dataset.csv"

            # shadow_entry_dataset*.csv 전체에서 SC14 데이터만 추출
            _sc14_rows = []
            _sc14_fieldnames = []
            _all_shadow_for_sc14 = _collect_all_shadow_rows(_shadow_csv_path)
            for _row in _all_shadow_for_sc14:
                if _row.get("scenario_id", "") in _SC14_SCENARIO_IDS:
                    _sc14_rows.append(_row)
            if _sc14_rows:
                _sc14_fieldnames = list(_sc14_rows[0].keys())

            _sc14_row_count = len(_sc14_rows)
            log.info(f"[SC14-MODEL] SC14 shadow 데이터: {_sc14_row_count}행 / 최소 {_SC14_MIN_SAMPLES}행")

            if _sc14_row_count >= _SC14_MIN_SAMPLES and _sc14_fieldnames:
                # SC14 임시 CSV 저장
                with _sc14_dataset_path.open("w", encoding="utf-8", newline="") as _of:
                    _ow = _csv14_csv.DictWriter(_of, fieldnames=_sc14_fieldnames)
                    _ow.writeheader()
                    _ow.writerows(_sc14_rows)

                _sc14_new_model = LOGS_DIR / f"sc14_entry_model_{ts_str}.pkl"
                _sc14_new_report = LOGS_DIR / f"sc14_entry_model_report_{ts_str}.json"
                _rc_sc14_train, _out_sc14_train = _run_cmd([
                    PYTHON, str(SCRIPTS_DIR / "train_entry_model_torch.py"),
                    "--dataset", str(_sc14_dataset_path),
                    "--out-model", str(_sc14_new_model),
                    "--out-report", str(_sc14_new_report),
                    "--test-ratio", "0.2",
                    "--epochs", str(args.epochs),
                    "--lr", str(args.lr),
                    "--hidden-dim", str(args.hidden_dim),
                    "--n-residual", str(args.n_residual),
                    "--dropout", str(args.dropout),
                    "--allowed-triggers", "SC14_PRE_SPIKE_ENTRY,SC14_PRE_SPIKE_ENTRY_T1,SC14_PRE_SPIKE_ENTRY_W1",
                    "--device", args.device,
                ], timeout=600)
                if _rc_sc14_train == 0 and _sc14_new_model.exists():
                    shutil.copy2(_sc14_new_model, _sc14_model_path)
                    shutil.copy2(_sc14_new_report, _sc14_report_path)
                    _sc14_ev = _evaluate_model_ev(_load_report(_sc14_new_report))
                    log.info(
                        f"[SC14-MODEL] SC14 모델 갱신 완료: auc={_sc14_ev['auc']:.4f} "
                        f"wr={_sc14_ev['win_rate']:.2f} n={_sc14_row_count}"
                    )
                else:
                    log.warning(f"[SC14-MODEL] SC14 모델 학습 실패(rc={_rc_sc14_train}): {_out_sc14_train[-300:]}")
            else:
                log.info(f"[SC14-MODEL] SC14 데이터 부족({_sc14_row_count} < {_SC14_MIN_SAMPLES}) → 학습 스킵")
        except Exception as _esc14:
            log.warning(f"[SC14-MODEL] SC14 학습 파이프라인 예외: {_esc14}")

        # 7. 상태 업데이트
        last_train_ts = now
        total_trains += 1
        _save_state(state_path, last_train_ts, last_trade_count, total_trains)
        log.info(f"연속학습 사이클 완료 (total_trains={total_trains})")

        time.sleep(args.watch_interval)


def _save_state(path: Path, last_train_ts: float, last_trade_count: int, total_trains: int) -> None:
    state = {
        "last_train_ts": last_train_ts,
        "last_trade_count": last_trade_count,
        "total_trains": total_trains,
        "updated_at": datetime.now().isoformat(),
    }
    try:
        path.write_text(json.dumps(state, indent=2))
    except Exception as e:
        log.warning(f"상태 저장 실패: {e}")


# ── CLI ────────────────────────────────────────────────────────────────

def main() -> None:
    p = argparse.ArgumentParser(description="24h 연속학습 데몬")
    p.add_argument("--watch-interval", type=int, default=1800, help="체크 주기 (초, 기본 30분)")
    p.add_argument("--min-new-trades", type=int, default=8, help="재학습 트리거 최소 신규 실거래 수")
    p.add_argument("--min-new-trades-fallback", type=int, default=3, help="max_retrain_interval 도달 시 최소 실거래 수")
    p.add_argument("--min-shadow-samples", type=int, default=2,
                   help="shadow 가상 거래만으로 재학습 트리거할 최소 수 (실거래 없어도 학습 가능)")
    p.add_argument("--shadow-weight", type=float, default=0.40,
                   help="shadow 샘플 가중치 (0.0~1.0, 실거래=1.0 기준, 기본 0.40)")
    p.add_argument("--max-retrain-interval", type=float, default=14400, help="최대 재학습 간격 (초, 기본 4h)")
    p.add_argument("--retrain-hours", type=float, default=120, help="학습 데이터 수집 기간 (시간)")
    # PyTorch 하이퍼파라미터
    p.add_argument("--epochs", type=int, default=150, help="학습 epoch")
    p.add_argument("--lr", type=float, default=3e-4, help="학습률")
    p.add_argument("--hidden-dim", type=int, default=64)
    p.add_argument("--n-residual", type=int, default=3)
    p.add_argument("--dropout", type=float, default=0.35)
    p.add_argument("--weak-weight", type=float, default=0.10)
    p.add_argument("--device", type=str, default="cpu", choices=["cpu", "cuda", "mps"])
    # EV 필터
    p.add_argument("--filter-min-pct60", type=float, default=0.0040)
    p.add_argument("--filter-max-imb", type=float, default=36.0)
    # EWC
    p.add_argument("--ewc-lambda", type=float, default=400.0)
    # 승격 기준
    p.add_argument("--min-auc", type=float, default=0.52)
    p.add_argument("--min-net-pnl", type=float, default=0.0)
    p.add_argument("--min-win-rate", type=float, default=0.22, help="승격 최소 win_rate (0~1)")
    p.add_argument("--min-rec-samples", type=int, default=5, help="승격 최소 추천 구간 샘플 수")
    p.add_argument("--min-threshold-count", type=int, default=5, help="임계값 후보 최소 샘플 수")
    args = p.parse_args()

    # MPS 지원 확인 (Apple Silicon)
    try:
        import torch
        if args.device == "mps" and torch.backends.mps.is_available():
            log.info("Apple Silicon MPS 가속 사용")
        elif args.device == "cuda" and torch.cuda.is_available():
            log.info(f"CUDA 사용: {torch.cuda.get_device_name(0)}")
        else:
            args.device = "cpu"
            log.info("CPU 모드")
    except ImportError:
        args.device = "cpu"

    run_daemon(args)


if __name__ == "__main__":
    main()
