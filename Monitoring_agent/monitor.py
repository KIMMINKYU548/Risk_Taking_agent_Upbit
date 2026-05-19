from __future__ import annotations

import asyncio
import csv
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from dotenv import load_dotenv

# Ensure project root is importable when running monitor.py directly.
ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from upbit_agent_v6.core.rate_limiter import TokenBucket
from upbit_agent_v6.repositories.errors import UpbitApiError
from upbit_agent_v6.repositories.upbit_rest import UpbitRestRepository


@dataclass
class MonitorConfig:
    interval_sec: float = 0.5
    # [2026-05-02] v3.5 — 14건 데이터 분포 적합 조정 (MFE 평균 +0.60%, TP1.5% 도달 17%만)
    take_profit_pct: float = 0.010                    # 1.5% → 1.0% (분포 적합)
    stop_loss_pct: float = 0.007                      # 1.0% → 0.7% (타이트)
    trailing_start_pct: float = 0.005                 # 2.0% → 0.5% (조기 활성화)
    trailing_stop_pct: float = 0.004                  # 1.0% → 0.4% (peak 후 0.92% drop)
    atr_enabled: bool = True
    atr_period: int = 14
    atr_candle_count: int = 40
    atr_refresh_sec: float = 20.0
    atr_stop_mult: float = 1.0
    max_dynamic_sl_pct: float = 0.012
    atr_trailing_start_mult: float = 2.0
    atr_trailing_stop_mult: float = 1.2
    heartbeat_log_sec: float = 30.0
    exit_order_mode: str = "market"  # market | limit
    cancel_open_ask_before_sell: bool = True
    time_stop_enabled: bool = True
    time_stop_max_hold_sec: float = 300.0
    time_stop_max_pnl_pct: float = 0.003
    use_trigger_exit_profile: bool = True
    breakout_take_profit_pct: float = 0.015
    breakout_stop_loss_pct: float = 0.01
    breakout_trailing_start_pct: float = 0.02
    breakout_trailing_stop_pct: float = 0.01
    breakout_time_stop_max_hold_sec: float = 300.0
    breakout_time_stop_max_pnl_pct: float = 0.003
    # [2026-05-02] v3.5 — 풀백 default(레거시) 분포 적합
    pullback_take_profit_pct: float = 0.012           # 3.0% → 1.2%
    pullback_stop_loss_pct: float = 0.007             # 1.0% → 0.7%
    pullback_trailing_start_pct: float = 0.005        # 1.2% → 0.5%
    pullback_trailing_stop_pct: float = 0.004         # 0.7% → 0.4%
    pullback_time_stop_max_hold_sec: float = 1200.0
    pullback_time_stop_max_pnl_pct: float = 0.01
    pullback_partial_take_enabled: bool = True
    # [2026-05-02] v3.5 — partial @+0.3% (70% 익절 + breakeven trail)
    #   분석 결과: +0.3% 도달 7/12 (가장 높은 통과율). +0.5%/+0.7%은 4/12.
    pullback_partial_take_pct: float = 0.003          # 1.2% → 0.3% (대부분 익절)
    pullback_partial_take_ratio: float = 0.70         # 0.45 → 0.70 (대부분 청산, 본전권 확보)
    pullback_partial_take_full_close: bool = False
    pullback_post_partial_stop_pct: float = 0.001     # 0.0 → 0.1% (breakeven 약간 위 stop)
    pullback_post_partial_trailing_stop_pct: float = 0.0
    # [2026-05-11 v5] Tier-Adaptive 4티어 (mini 폐지, tiny 통합)
    #   entry_trigger: pullback_tiny / pullback_shallow / pullback_mid / pullback_deep
    #   tiny:    TP 0.4% / SL 0.3% (수수료 0.1%×2=0.2% 회수만 가능 — 가장 보수)
    #   shallow: TP 0.6% / SL 0.4%
    #   mid:     TP 1.0% / SL 0.6%
    #   deep:    TP 1.5% / SL 0.8%
    pullback_tiny_take_profit_pct: float = 0.004          # Tiny TP 0.4% (수수료 회수)
    pullback_tiny_stop_loss_pct: float = 0.003            # Tiny SL 0.3%
    pullback_tiny_time_stop_max_hold_sec: float = 600.0   # 10분 (좁은 풀백은 빠른 결판)
    pullback_mini_take_profit_pct: float = 0.004          # Mini→Tiny와 동일 (호환)
    pullback_mini_stop_loss_pct: float = 0.003
    pullback_mini_time_stop_max_hold_sec: float = 600.0
    pullback_shallow_take_profit_pct: float = 0.006       # Shallow TP 0.6%
    pullback_shallow_stop_loss_pct: float = 0.004         # Shallow SL 0.4%
    pullback_shallow_time_stop_max_hold_sec: float = 900.0   # 15분
    pullback_mid_take_profit_pct: float = 0.010           # Mid TP 1.0%
    pullback_mid_stop_loss_pct: float = 0.006             # Mid SL 0.6%
    pullback_mid_time_stop_max_hold_sec: float = 1500.0   # 25분
    pullback_deep_take_profit_pct: float = 0.015          # Deep TP 1.5%
    pullback_deep_stop_loss_pct: float = 0.008            # Deep SL 0.8%
    pullback_deep_time_stop_max_hold_sec: float = 2400.0  # 40분
    # SC10 MTF 추세 진입 전용 청산 프로파일
    sc10_take_profit_pct: float = 0.012       # Shadow TP와 동일
    sc10_stop_loss_pct: float = 0.012         # Shadow SL과 동일
    sc10_trailing_start_pct: float = 0.008    # 추세 추종 특성 → 빠른 트레일링
    sc10_trailing_stop_pct: float = 0.006
    sc10_time_stop_max_hold_sec: float = 900.0   # 15분 (Shadow max_hold와 동일)
    sc10_time_stop_max_pnl_pct: float = 0.008    # 0.8% 이상 수익 시 타임스탑 무효
    score_hold_extension_enabled: bool = True
    score_mid_threshold: float = 55.0
    score_high_threshold: float = 70.0
    score_hold_mid_mult: float = 1.35
    score_hold_high_mult: float = 1.8
    score_pnl_mid_mult: float = 1.25
    score_pnl_high_mult: float = 1.6
    score_hold_max_sec: float = 86400.0
    fee_rate: float = 0.0005
    dry_run: bool = False
    log_dir: str = str(ROOT_DIR / "Monitoring_agent" / "logs")
    # TP 체결 보장 옵션: "market"(기본) | "limit"
    # "limit" 모드 시 TP 감지 순간 entry*(1+tp_pct) 가격으로 limit ask 제출,
    # tp_limit_order_timeout_sec 내 미체결 시 취소 후 market fallback
    tp_exit_mode: str = "market"
    tp_limit_order_timeout_sec: float = 3.0
    # SL 지정가 체결 옵션: "market"(기본) | "limit"
    # "limit" 모드 시 SL 감지 순간 현재가 기준 limit ask 제출,
    # sl_limit_order_timeout_sec 내 미체결 시 취소 후 시장가 폴백 (손실 확대 방지 보장)
    sl_exit_mode: str = "market"
    sl_limit_order_timeout_sec: float = 5.0
    # [F3] partial_take_profit 지정가 체결 옵션: "market"(기본) | "limit"
    # "limit" 모드 시 partial 감지 순간 entry*(1+partial_take_pct) 가격으로 limit ask 제출.
    # timeout_sec 내 미체결 시 취소하고 시장가 폴백.
    # 저가 코인에서 partial 시장가 매도가 1 tick 슬리피지로 본전화되는 것을 방지.
    partial_exit_mode: str = "market"
    partial_limit_order_timeout_sec: float = 2.0
    # 트레일링 스탑 활성화 여부 (false 시 TP/SL 고정 청산만 사용)
    trailing_enabled: bool = True
    # 에이전트가 매수하지 않은 포지션(trades.jsonl에 없는 unknown trigger) 모니터링 제외
    # False(기본): 모든 보유 코인 모니터링 (이전 세션 포지션 보호)
    # True: 이번 세션에서 매수한 포지션만 모니터링
    skip_unknown_positions: bool = False
    # [2026-04-27] 진입 보호 구간 타이트 SL
    #   진입 후 entry_protection_sec 이내에는 평상시 SL보다 타이트한 SL을 적용.
    #   빠른 역방향 이탈(진입 직후 SL) 시 손실을 최소화.
    #   0=비활성. pullback_mid SL=1.8% 기준 → 보호구간 50% = 0.9%.
    entry_protection_sec: float = 0.0        # 보호 구간 (초). 예: 120.0
    entry_protection_sl_mult: float = 0.5    # 보호 구간 내 SL 배수. 예: 0.5 (절반)
    # [2026-05-02] v3.5 — Peak-Too-Fast 즉시 컷
    #   진입 후 peak_too_fast_check_sec 시점의 peak 값이 peak_too_fast_min_pnl 미만이면
    #   "이미 반등이 끝난 신호"로 판단해 즉시 청산. 14건 분석에서 Peak<70s인 거래는
    #   100% 패배 (5/5: MANTRA 1s, ARKM 0s, ORCA 14s, KNC 39s, KNC 62s).
    peak_too_fast_enabled: bool = True
    peak_too_fast_check_sec: float = 60.0    # 진입 후 60초 시점 검사
    peak_too_fast_min_pnl: float = 0.001     # peak이 +0.1% 미만이면 컷


class PositionMonitor:
    def __init__(self, repo: UpbitRestRepository, config: MonitorConfig) -> None:
        self._repo = repo
        self._config = config
        self._peak_price: dict[str, float] = {}
        self._last_summary_ts: float = 0.0
        self._last_heartbeat_log_ts: float = 0.0
        self._atr_cache: dict[str, tuple[float, float]] = {}
        self._first_seen_ts: dict[str, float] = {}
        self._partial_taken: dict[str, bool] = {}
        self._entry_trigger_by_market: dict[str, str] = {}
        self._entry_score_by_market: dict[str, float] = {}
        self._trades_log_cursor: int = 0
        # ── 체결내역 폴링 (closed_orders) ────────────────────────────────────
        self._closed_orders_seen_uuids: set[str] = set()
        self._last_closed_orders_poll_ts: float = 0.0
        # ── trade_history.csv 누적 기록 ───────────────────────────────────────
        # market별 미매칭 done bid (체결된 매수 대기)
        self._pending_bid_by_market: dict[str, dict] = {}
        # market별 마지막 done bid 이전 cancel 건수
        self._cancel_count_since_last_bid: dict[str, int] = {}
        # 이미 CSV에 기록한 pair_key(bid_uuid:ask_uuid) 중복 방지
        self._csv_written_pair_keys: set[str] = set()
        # ── SC10 동적 파라미터 hot-reload ─────────────────────────────────────
        self._sc10_params_path = str(
            ROOT_DIR / "upbit_agent_v6" / "config" / "best_sc10_params.json"
        )
        self._last_sc10_params_reload_ts: float = 0.0
        self._last_sc10_params_mtime: float = 0.0
        self._reload_sc10_params(force=True)

    def _reload_sc10_params(self, force: bool = False) -> None:
        """best_sc10_params.json 변경 시 MonitorConfig의 SC10 exit 파라미터를 업데이트."""
        now = time.time()
        if not force and now - self._last_sc10_params_reload_ts < 300.0:
            return
        self._last_sc10_params_reload_ts = now
        try:
            if not os.path.exists(self._sc10_params_path):
                return
            mtime = os.path.getmtime(self._sc10_params_path)
            if not force and mtime <= self._last_sc10_params_mtime:
                return
            data = json.loads(open(self._sc10_params_path, encoding="utf-8").read())
            ex = data.get("exit", {})
            if ex.get("tp_pct"):
                self._config.sc10_take_profit_pct = float(ex["tp_pct"])
            if ex.get("sl_pct"):
                self._config.sc10_stop_loss_pct = float(ex["sl_pct"])
            if ex.get("trailing_start_pct"):
                self._config.sc10_trailing_start_pct = float(ex["trailing_start_pct"])
            if ex.get("trailing_stop_pct"):
                self._config.sc10_trailing_stop_pct = float(ex["trailing_stop_pct"])
            if ex.get("max_hold_sec"):
                self._config.sc10_time_stop_max_hold_sec = float(ex["max_hold_sec"])
            if ex.get("time_stop_max_pnl_pct"):
                self._config.sc10_time_stop_max_pnl_pct = float(ex["time_stop_max_pnl_pct"])
            self._last_sc10_params_mtime = mtime
            src = data.get("source_scenario", "?")
            print(
                f"[UpbitMonitor][SC10] exit params hot-reloaded: source={src} "
                f"tp={self._config.sc10_take_profit_pct:.4f} "
                f"hold={self._config.sc10_time_stop_max_hold_sec:.0f}s",
                flush=True,
            )
        except Exception as _e:
            print(f"[UpbitMonitor][SC10] exit params reload failed: {_e}", flush=True)

    @staticmethod
    def _to_float(value) -> float | None:
        try:
            if value is None:
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _format_price(price: float) -> str:
        return f"{price:.8f}".rstrip("0").rstrip(".")

    @staticmethod
    def _upbit_price_tick(price: float) -> float:
        """업비트 호가 단위 반환 (가격대별 최소 주문 단위)"""
        if price < 10:       return 0.01
        elif price < 100:    return 0.1
        elif price < 1000:   return 1.0
        elif price < 10000:  return 5.0
        elif price < 50000:  return 10.0
        elif price < 100000: return 50.0
        elif price < 500000: return 100.0
        elif price < 1000000: return 500.0
        else:                return 1000.0

    @staticmethod
    def _round_limit_ask(price: float) -> float:
        """매도 한도주문 가격을 업비트 호가단위로 올림 처리 (최소 TP 보장)"""
        import math
        if price < 10:        tick = 0.01
        elif price < 100:     tick = 0.1
        elif price < 1000:    tick = 1.0
        elif price < 10000:   tick = 5.0
        elif price < 50000:   tick = 10.0
        elif price < 100000:  tick = 50.0
        elif price < 500000:  tick = 100.0
        elif price < 1000000: tick = 500.0
        else:                 tick = 1000.0
        return math.ceil(price / tick) * tick

    @staticmethod
    def _clip(value: float, low: float, high: float) -> float:
        return max(low, min(high, value))

    def _compute_entry_score(self, item: dict) -> float:
        # Lightweight score from entry-time features in trades.jsonl.
        rvi = self._to_float(item.get("rvi"))
        obp = self._to_float(item.get("obp"))
        pa = self._to_float(item.get("pa"))
        spread = self._to_float(item.get("spread_pct"))
        best_share = self._to_float(item.get("best_share"))
        trigger = str(item.get("entry_trigger") or "unknown")

        score = 50.0
        if rvi is not None:
            score += self._clip((rvi - 1.0) * 2.0, -10.0, 18.0)
        if obp is not None:
            score += self._clip((obp - 0.8) * 35.0, -12.0, 15.0)
        if pa is not None:
            score += self._clip(pa * 20000.0, -10.0, 14.0)
        if spread is not None:
            score -= self._clip(spread * 2200.0, 0.0, 18.0)
        if best_share is not None:
            score += self._clip((best_share - 0.03) * 180.0, -6.0, 8.0)

        if trigger == "pullback":
            score += 2.0
        elif trigger == "breakout":
            score -= 1.0

        return self._clip(score, 0.0, 100.0)

    def _score_tier(self, score: float | None) -> str:
        if score is None:
            return "unknown"
        if score >= self._config.score_high_threshold:
            return "high"
        if score >= self._config.score_mid_threshold:
            return "mid"
        return "base"

    def _compute_atr(self, candles: list) -> float | None:
        if not candles or len(candles) < 3:
            return None
        ordered = list(reversed(candles))
        trs: list[float] = []
        prev_close: float | None = None
        for c in ordered:
            high = self._to_float(getattr(c, "high_price", None))
            low = self._to_float(getattr(c, "low_price", None))
            close = self._to_float(getattr(c, "trade_price", None))
            if close is None or close <= 0:
                continue
            if prev_close is None:
                prev_close = close
                continue
            if high is not None and low is not None and high >= low:
                tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
            else:
                tr = abs(close - prev_close)
            trs.append(max(0.0, tr))
            prev_close = close
        if not trs:
            return None
        period = max(1, min(self._config.atr_period, len(trs)))
        recent = trs[-period:]
        atr = sum(recent) / len(recent)
        return atr if atr > 0 else None

    async def _get_atr(self, market: str) -> float | None:
        if not self._config.atr_enabled:
            return None
        now_ts = time.time()
        cached = self._atr_cache.get(market)
        if cached and now_ts - cached[0] < self._config.atr_refresh_sec:
            return cached[1]
        candles = await self._repo.get_minute_candles(
            market=market,
            unit=1,
            count=max(self._config.atr_candle_count, self._config.atr_period + 2),
        )
        atr = self._compute_atr(candles)
        if atr is None:
            return None
        self._atr_cache[market] = (now_ts, atr)
        return atr

    async def _log(self, path: str, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=True)

        def _write() -> None:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")

        await asyncio.to_thread(_write)

    @staticmethod
    def _read_trade_entries(path: str, cursor: int) -> tuple[int, list[dict]]:
        rows: list[dict] = []
        if not os.path.exists(path):
            return cursor, rows
        with open(path, "r", encoding="utf-8") as f:
            f.seek(cursor)
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                market = item.get("market")
                trigger = item.get("entry_trigger")
                if market and trigger:
                    rows.append({"market": market, "entry_trigger": trigger, "item": item})
            return f.tell(), rows

    @staticmethod
    def _load_trade_entries_snapshot(path: str) -> tuple[int, list[dict]]:
        rows: list[dict] = []
        if not os.path.exists(path):
            return 0, rows
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                market = item.get("market")
                trigger = item.get("entry_trigger")
                if market and trigger:
                    rows.append({"market": market, "entry_trigger": trigger, "item": item})
            return f.tell(), rows

    async def _sync_entry_triggers(self, trades_log_path: str, bootstrap: bool = False) -> None:
        if bootstrap:
            cursor, rows = await asyncio.to_thread(
                self._load_trade_entries_snapshot, trades_log_path
            )
            self._trades_log_cursor = cursor
        else:
            cursor, rows = await asyncio.to_thread(
                self._read_trade_entries, trades_log_path, self._trades_log_cursor
            )
            self._trades_log_cursor = cursor
        for row in rows:
            self._entry_trigger_by_market[str(row["market"])] = str(row["entry_trigger"])
            item = row.get("item")
            if isinstance(item, dict):
                self._entry_score_by_market[str(row["market"])] = self._compute_entry_score(item)

    async def _load_positions(self) -> list[dict]:
        accounts = await self._repo.get_accounts()
        out: list[dict] = []
        for acc in accounts:
            if acc.currency == "KRW":
                continue
            try:
                qty = float(acc.balance)
                avg_buy = float(acc.avg_buy_price or "0")
            except ValueError:
                continue
            if qty <= 0 or avg_buy <= 0:
                continue
            market = f"KRW-{acc.currency}"
            out.append({"market": market, "qty": qty, "avg_buy": avg_buy})
        return out

    async def _current_trade_prices(self, markets: list[str]) -> dict[str, float]:
        if not markets:
            return {}
        data = await self._repo._request("GET", "/v1/ticker", params={"markets": ",".join(markets)})
        prices: dict[str, float] = {}
        for item in data:
            market = item.get("market")
            price = item.get("trade_price")
            if market and price:
                prices[market] = float(price)
        return prices

    @staticmethod
    def _bootstrap_closed_orders_uuids(log_path: str) -> set[str]:
        """기존 closed_orders.jsonl에서 uuid를 읽어 재시작 시 중복 방지."""
        seen: set[str] = set()
        if not os.path.exists(log_path):
            return seen
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    uid = item.get("uuid")
                    if uid:
                        seen.add(str(uid))
        except OSError:
            pass
        return seen

    @staticmethod
    def _bootstrap_trade_history_csv(csv_path: str) -> set[str]:
        """기존 trade_history.csv에서 이미 기록된 pair_key(bid_uuid:ask_uuid)를 읽어 중복 방지."""
        written: set[str] = set()
        if not os.path.exists(csv_path):
            return written
        try:
            with open(csv_path, "r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    bid_uuid = row.get("bid_uuid", "")
                    ask_uuid = row.get("ask_uuid", "")
                    if bid_uuid and ask_uuid:
                        written.add(f"{bid_uuid}:{ask_uuid}")
        except OSError:
            pass
        return written

    def _bootstrap_from_closed_orders(self, closed_orders_path: str, csv_path: str) -> None:
        """재시작 시 closed_orders.jsonl 전체를 재처리해 trade_history.csv 를 동기화."""
        records: list[dict] = []
        if not os.path.exists(closed_orders_path):
            return
        try:
            with open(closed_orders_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError as exc:
            print(f"[UpbitMonitor][trade_csv] bootstrap read error: {exc}", flush=True)
            return
        records.sort(key=lambda r: r.get("created_at", ""))
        self._process_closed_orders_for_csv(records, csv_path)
        print(
            f"[UpbitMonitor][trade_csv] bootstrap: {len(records)} record(s) processed",
            flush=True,
        )

    def _write_trade_csv(self, csv_path: str, row: dict) -> None:
        """trade_history.csv 에 한 행 append. 파일이 없으면 헤더와 함께 생성."""
        fieldnames = [
            "date", "market",
            "entry_time", "exit_time",
            "entry_price", "exit_price",
            "volume",
            "entry_funds_krw", "exit_funds_krw",
            "fee_buy", "fee_sell",
            "net_pnl_krw", "roi_pct",
            "exit_type",
            "cancelled_orders_before_entry",
            "bid_uuid", "ask_uuid",
        ]
        is_new = not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0
        try:
            with open(csv_path, "a", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                if is_new:
                    writer.writeheader()
                writer.writerow(row)
        except OSError as exc:
            print(f"[UpbitMonitor][trade_csv] write error: {exc}", flush=True)

    def _process_closed_orders_for_csv(self, orders: list[dict], csv_path: str) -> None:
        """정렬된 주문 목록(created_at 오름차순)을 처리해 bid/ask 매칭 후 CSV 갱신.

        - cancel bid  → 해당 market의 취소 카운터 +1
        - done bid    → _pending_bid_by_market 에 저장, 취소 카운터 리셋
        - done ask    → pending bid와 매칭 → CSV 행 기록
        """
        KST = timezone(timedelta(hours=9))

        for order in orders:
            market = order.get("market", "")
            side = order.get("side", "")
            state = order.get("state", "")
            uid = order.get("uuid", "")

            if side == "bid":
                exec_vol = float(order.get("executed_volume") or 0)
                if state == "cancel" and exec_vol == 0:
                    # 완전 미체결 취소 → cancel 카운터 증가
                    self._cancel_count_since_last_bid[market] = (
                        self._cancel_count_since_last_bid.get(market, 0) + 1
                    )
                elif state == "done" or (state == "cancel" and exec_vol > 0):
                    # done 또는 부분체결 후 취소(partial fill cancel) → pending bid로 저장
                    if exec_vol > 0:
                        self._pending_bid_by_market[market] = {
                            "uuid": uid,
                            "avg_price": float(order.get("avg_price") or 0),
                            "executed_volume": exec_vol,
                            "executed_funds": float(order.get("executed_funds") or 0),
                            "paid_fee": float(order.get("paid_fee") or 0),
                            "created_at": order.get("created_at", ""),
                            "cancelled_before": self._cancel_count_since_last_bid.get(market, 0),
                            # [F1] 부분 매도 추적용: 잔여 볼륨 / 누적 매도 볼륨
                            "remaining_volume": exec_vol,
                            "matched_ask_volume": 0.0,
                        }
                        self._cancel_count_since_last_bid[market] = 0

            elif side == "ask" and (
                state == "done"
                or (state == "cancel" and float(order.get("executed_volume") or 0) > 0)
            ):
                # done 또는 매도 부분체결취소(partial fill cancel) 모두 PnL 집계 대상
                pending = self._pending_bid_by_market.get(market)
                if pending is None:
                    continue

                pair_key = f"{pending['uuid']}:{uid}"
                if pair_key in self._csv_written_pair_keys:
                    # 이미 기록된 (bid, ask) 쌍은 스킵 — 단, pending 자체는 잔여
                    # 매도가 더 들어올 수 있으니 삭제하지 않음
                    continue

                ask_exec_vol = float(order.get("executed_volume") or 0)
                if ask_exec_vol <= 0:
                    continue

                bid_price = pending["avg_price"]
                ask_price = float(order.get("avg_price") or 0)
                # [F1] 한 매수에 대한 다중 매도(부분익절+잔여청산) 비례 분배.
                # ratio = 이번 ask 체결량 / 매수 시 전체 체결량
                # 매수 비용/수수료를 ratio만큼 매칭해 net_pnl 계산.
                bid_total_vol = max(1e-12, float(pending.get("executed_volume", 0.0)))
                ratio = min(1.0, ask_exec_vol / bid_total_vol)
                entry_funds_full = float(pending.get("executed_funds") or 0)
                fee_buy_full = float(pending.get("paid_fee") or 0)
                volume = ask_exec_vol
                entry_funds = entry_funds_full * ratio
                exit_funds = float(order.get("executed_funds") or 0)
                fee_buy = fee_buy_full * ratio
                fee_sell = float(order.get("paid_fee") or 0)
                net_pnl = (exit_funds - fee_sell) - (entry_funds + fee_buy)
                roi_pct = (ask_price - bid_price) / bid_price * 100.0 if bid_price > 0 else 0.0

                entry_dt_str = pending["created_at"]
                exit_dt_str = order.get("created_at", "")
                try:
                    entry_dt = datetime.fromisoformat(entry_dt_str).astimezone(KST)
                    date_str = entry_dt.strftime("%Y-%m-%d")
                    entry_time_str = entry_dt.strftime("%H:%M:%S")
                    exit_time_str = datetime.fromisoformat(exit_dt_str).astimezone(KST).strftime("%H:%M:%S")
                except Exception:
                    date_str = ""
                    entry_time_str = entry_dt_str
                    exit_time_str = exit_dt_str

                csv_row = {
                    "date": date_str,
                    "market": market,
                    "entry_time": entry_time_str,
                    "exit_time": exit_time_str,
                    "entry_price": round(bid_price, 4),
                    "exit_price": round(ask_price, 4),
                    "volume": round(volume, 8),
                    "entry_funds_krw": round(entry_funds, 0),
                    "exit_funds_krw": round(exit_funds, 0),
                    "fee_buy": round(fee_buy, 2),
                    "fee_sell": round(fee_sell, 2),
                    "net_pnl_krw": round(net_pnl, 0),
                    "roi_pct": round(roi_pct, 4),
                    "exit_type": order.get("ord_type", ""),
                    "cancelled_orders_before_entry": pending["cancelled_before"],
                    "bid_uuid": pending["uuid"],
                    "ask_uuid": uid,
                }
                self._write_trade_csv(csv_path, csv_row)
                self._csv_written_pair_keys.add(pair_key)
                # [F1] 잔여 볼륨 갱신 — 0에 근접하면 pending 제거.
                pending["matched_ask_volume"] = (
                    float(pending.get("matched_ask_volume", 0.0)) + ask_exec_vol
                )
                pending["remaining_volume"] = max(
                    0.0, bid_total_vol - pending["matched_ask_volume"]
                )
                _eps = max(1e-9, bid_total_vol * 1e-6)
                if pending["remaining_volume"] <= _eps:
                    del self._pending_bid_by_market[market]
                print(
                    f"[UpbitMonitor][trade_csv] {market} {date_str} "
                    f"{entry_time_str}→{exit_time_str} "
                    f"vol={volume:.8f}/{bid_total_vol:.8f} "
                    f"pnl={net_pnl:+.0f}KRW roi={roi_pct:+.2f}% "
                    f"cancel_before={pending['cancelled_before']}",
                    flush=True,
                )

    async def _poll_closed_orders(self, log_path: str, csv_path: str = "") -> None:
        """Upbit /v1/orders/closed 를 폴링해 체결 내역을 closed_orders.jsonl 에 기록.

        자동청산(sell_sent)과 수동청산 모두 포착.
        uuid 중복 방지로 동일 체결이 여러 번 기록되지 않는다.
        새로 기록된 주문은 trade_history.csv 에도 누적된다.
        """
        try:
            orders = await self._repo.get_closed_orders(limit=100)
        except Exception as exc:
            print(f"[UpbitMonitor][closed_orders] poll error: {exc}", flush=True)
            return

        new_count = 0
        csv_records: list[dict] = []

        for order in orders:
            uid = order.get("uuid", "")
            if not uid or uid in self._closed_orders_seen_uuids:
                continue

            state = order.get("state", "")
            if state not in ("done", "cancel"):
                continue

            side = order.get("side", "")
            market = order.get("market", "")

            try:
                exec_volume = float(order.get("executed_volume") or 0)
                exec_funds = float(order.get("executed_funds") or 0)
                paid_fee = float(order.get("paid_fee") or 0)
                remaining_fee = float(order.get("remaining_fee") or 0)
                reserved_fee = float(order.get("reserved_fee") or 0)
            except (TypeError, ValueError):
                self._closed_orders_seen_uuids.add(uid)
                continue

            avg_price = exec_funds / exec_volume if exec_volume > 0 else 0.0

            # 정산금액: 매도(ask)=수령금-수수료, 매수(bid)=-(지불금+수수료)
            if side == "ask":
                net_krw = exec_funds - paid_fee
            else:
                net_krw = -(exec_funds + paid_fee)

            record = {
                "ts": time.time(),
                "event": "order_closed",
                "uuid": uid,
                "market": market,
                "side": side,
                "state": state,
                "ord_type": order.get("ord_type"),
                "avg_price": round(avg_price, 8),
                "executed_volume": exec_volume,
                "executed_funds": round(exec_funds, 4),
                "paid_fee": round(paid_fee, 4),
                "remaining_fee": round(remaining_fee, 4),
                "reserved_fee": round(reserved_fee, 4),
                "net_krw": round(net_krw, 4),
                "created_at": order.get("created_at"),
                "trades": order.get("trades", []),
            }
            await self._log(log_path, record)
            self._closed_orders_seen_uuids.add(uid)
            new_count += 1

            # CSV 처리용 정규화 레코드 수집
            csv_records.append({
                "uuid": uid,
                "market": market,
                "side": side,
                "state": state,
                "ord_type": order.get("ord_type", ""),
                "avg_price": round(avg_price, 8),
                "executed_volume": exec_volume,
                "executed_funds": round(exec_funds, 4),
                "paid_fee": round(paid_fee, 4),
                "created_at": order.get("created_at", ""),
            })

        if new_count > 0:
            print(
                f"[UpbitMonitor][closed_orders] {new_count} new order(s) logged → {log_path}",
                flush=True,
            )

        # 새 주문을 created_at 오름차순으로 정렬 후 CSV 매칭 처리
        if csv_records and csv_path:
            csv_records.sort(key=lambda r: r.get("created_at", ""))
            self._process_closed_orders_for_csv(csv_records, csv_path)

    async def _sell(
        self,
        market: str,
        qty: float,
        price: float,
        reason: str,
        log_path: str,
        entry: float,
        pnl_pct: float,
        peak: float,
        drawdown_pct: float,
        entry_trigger: str | None = None,
        atr_value: float | None = None,
        dynamic_sl_pct: float | None = None,
        dynamic_trailing_start_pct: float | None = None,
        dynamic_trailing_stop_pct: float | None = None,
        applied_tp_pct: float | None = None,
        applied_time_stop_hold_sec: float | None = None,
        applied_time_stop_pnl_pct: float | None = None,
        entry_score: float | None = None,
        score_tier: str | None = None,
    ) -> bool:
        fee_rate = max(0.0, float(self._config.fee_rate))
        gross_pnl_krw_est = (price - entry) * qty
        fee_krw_est = (entry + price) * qty * fee_rate
        net_pnl_krw_est = gross_pnl_krw_est - fee_krw_est
        if self._config.cancel_open_ask_before_sell and not self._config.dry_run:
            await self._cancel_waiting_ask_orders(market=market, log_path=log_path)

        # TP limit order 모드: take_profit 사유 + tp_exit_mode=="limit" 인 경우
        # entry*(1+tp_pct) 가격으로 limit ask 제출 후 timeout 내 미체결 시 market fallback
        use_tp_limit = (
            reason == "take_profit"
            and self._config.tp_exit_mode == "limit"
            and applied_tp_pct is not None
            and entry > 0
            and not self._config.dry_run
        )
        if use_tp_limit:
            tp_limit_price = entry * (1.0 + applied_tp_pct)
            tp_limit_price = self._round_limit_ask(tp_limit_price)
            tp_payload = {
                "market": market,
                "side": "ask",
                "volume": f"{qty:.8f}",
                "price": self._format_price(tp_limit_price),
                "ord_type": "limit",
            }
            try:
                tp_resp = await self._repo.post_order(tp_payload)
                tp_uuid = tp_resp.uuid
                timeout_sec = max(1.0, float(self._config.tp_limit_order_timeout_sec))
                deadline = time.monotonic() + timeout_sec
                filled = False
                order_info = None
                _tp_poll_err = 0
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.5)
                    try:
                        order_info = await self._repo.get_order(tp_uuid)
                        _tp_poll_err = 0
                        state = getattr(order_info, "state", None) or ""
                        if state in ("done", "cancel"):
                            filled = state == "done"
                            break
                    except Exception:
                        _tp_poll_err += 1
                        if _tp_poll_err >= 3:
                            break
                        await asyncio.sleep(0.3)
                if not filled:
                    # 폴링 오류 누적 시 취소 전 상태 재확인 (이중 청산 방지)
                    if _tp_poll_err >= 3:
                        try:
                            _recheck = await self._repo.get_order(tp_uuid)
                            if getattr(_recheck, "state", None) == "done":
                                filled = True
                                order_info = _recheck
                        except Exception:
                            pass
                    if not filled:
                        try:
                            await self._repo.delete_order(tp_uuid)
                        except Exception:
                            pass
                if filled:
                    _avg = getattr(order_info, "avg_price", None) if order_info is not None else None
                    fill_price_val = float(_avg) if _avg else tp_limit_price
                    gross = (fill_price_val - entry) * qty
                    fee = (entry + fill_price_val) * qty * max(0.0, float(self._config.fee_rate))
                    await self._log(
                        log_path,
                        {
                            "ts": time.time(),
                            "market": market,
                            "status": "sell_sent",
                            "reason": reason,
                            "entry_trigger": entry_trigger,
                            "order_uuid": tp_uuid,
                            "entry": entry,
                            "price": fill_price_val,
                            "sold_qty": qty,
                            "pnl_pct": (fill_price_val - entry) / entry,
                            "gross_pnl_krw_est": gross,
                            "fee_krw_est": fee,
                            "net_pnl_krw_est": gross - fee,
                            "peak": peak,
                            "drawdown_pct": drawdown_pct,
                            "tp_pct": applied_tp_pct,
                            "sl_pct": dynamic_sl_pct if dynamic_sl_pct is not None else self._config.stop_loss_pct,
                            "atr": atr_value,
                            "dynamic_sl_pct": dynamic_sl_pct,
                            "dynamic_trailing_start_pct": dynamic_trailing_start_pct,
                            "dynamic_trailing_stop_pct": dynamic_trailing_stop_pct,
                            "time_stop_hold_sec": applied_time_stop_hold_sec,
                            "time_stop_pnl_pct": applied_time_stop_pnl_pct,
                            "entry_score": entry_score,
                            "score_tier": score_tier,
                            "exit_order_mode": "tp_limit",
                        },
                    )
                    return True
            except Exception as err:
                await self._log(
                    log_path,
                    {
                        "ts": time.time(),
                        "market": market,
                        "status": "tp_limit_fail",
                        "reason": reason,
                        "error": str(err),
                    },
                )
            # TP 지정가 미체결/실패 → 포지션 유지, 시장가 매도 금지
            # (+0.5% 이상에서만 매도 보장, 다음 모니터링 사이클에서 재시도)
            return False

        # [F3] partial_take_profit 지정가 모드:
        # entry*(1 + pullback_partial_take_pct) 가격으로 limit ask 제출.
        # 저가 코인에서 시장가 매도 1 tick 슬리피지로 본전화되는 것을 방지.
        # timeout_sec 내 미체결 시 취소 후 시장가 폴백 (보유 절반은 반드시 청산).
        use_partial_limit = (
            reason == "partial_take_profit"
            and getattr(self._config, "partial_exit_mode", "market") == "limit"
            and entry > 0
            and not self._config.dry_run
        )
        if use_partial_limit:
            partial_pct = max(0.0, float(self._config.pullback_partial_take_pct))
            partial_limit_price = entry * (1.0 + partial_pct) if partial_pct > 0 else price
            partial_limit_price = self._round_limit_ask(partial_limit_price)
            partial_payload = {
                "market": market,
                "side": "ask",
                "volume": f"{qty:.8f}",
                "price": self._format_price(partial_limit_price),
                "ord_type": "limit",
            }
            try:
                p_resp = await self._repo.post_order(partial_payload)
                p_uuid = p_resp.uuid
                p_timeout = max(1.0, float(self._config.partial_limit_order_timeout_sec))
                p_deadline = time.monotonic() + p_timeout
                p_filled = False
                p_order_info = None
                _p_poll_err = 0
                while time.monotonic() < p_deadline:
                    await asyncio.sleep(0.5)
                    try:
                        p_order_info = await self._repo.get_order(p_uuid)
                        _p_poll_err = 0
                        st = getattr(p_order_info, "state", None) or ""
                        if st in ("done", "cancel"):
                            p_filled = st == "done"
                            break
                    except Exception:
                        _p_poll_err += 1
                        if _p_poll_err >= 3:
                            break
                        await asyncio.sleep(0.3)
                if not p_filled:
                    if _p_poll_err >= 3:
                        try:
                            _recheck = await self._repo.get_order(p_uuid)
                            if getattr(_recheck, "state", None) == "done":
                                p_filled = True
                                p_order_info = _recheck
                        except Exception:
                            pass
                    if not p_filled:
                        try:
                            await self._repo.delete_order(p_uuid)
                        except Exception:
                            pass
                if p_filled:
                    _avg = getattr(p_order_info, "avg_price", None) if p_order_info is not None else None
                    fill_price_val = float(_avg) if _avg else partial_limit_price
                    gross = (fill_price_val - entry) * qty
                    fee = (entry + fill_price_val) * qty * max(0.0, float(self._config.fee_rate))
                    await self._log(
                        log_path,
                        {
                            "ts": time.time(),
                            "market": market,
                            "status": "sell_sent",
                            "reason": reason,
                            "entry_trigger": entry_trigger,
                            "order_uuid": p_uuid,
                            "entry": entry,
                            "price": fill_price_val,
                            "sold_qty": qty,
                            "pnl_pct": (fill_price_val - entry) / entry,
                            "gross_pnl_krw_est": gross,
                            "fee_krw_est": fee,
                            "net_pnl_krw_est": gross - fee,
                            "peak": peak,
                            "drawdown_pct": drawdown_pct,
                            "tp_pct": applied_tp_pct,
                            "atr": atr_value,
                            "exit_order_mode": "partial_limit",
                        },
                    )
                    return True
                # 미체결: 시장가 폴백
                await self._log(
                    log_path,
                    {
                        "ts": time.time(),
                        "market": market,
                        "status": "partial_limit_timeout_fallback",
                        "reason": reason,
                        "partial_limit_price": partial_limit_price,
                    },
                )
            except Exception as err:
                await self._log(
                    log_path,
                    {
                        "ts": time.time(),
                        "market": market,
                        "status": "partial_limit_fail",
                        "reason": reason,
                        "error": str(err),
                    },
                )
            # partial 지정가 미체결/실패 → 시장가 폴백 (fall through)

        # SL 지정가 모드: stop_loss / trailing_stop / post_partial_stop 사유 + sl_exit_mode=="limit"
        # 현재가를 기준으로 limit ask 제출, sl_limit_order_timeout_sec 내 미체결 시 취소 후 시장가 폴백
        # (SL은 반드시 체결되어야 하므로 폴백 시장가 매도 보장)
        use_sl_limit = (
            reason in ("stop_loss", "trailing_stop", "post_partial_stop")
            and self._config.sl_exit_mode == "limit"
            and price > 0
            and not self._config.dry_run
        )
        if use_sl_limit:
            sl_limit_price = self._round_limit_ask(price)  # floor: 시장가 이하 → 즉시 체결 가능
            if sl_limit_price <= 0:
                sl_limit_price = price
            sl_payload = {
                "market": market,
                "side": "ask",
                "volume": f"{qty:.8f}",
                "price": self._format_price(sl_limit_price),
                "ord_type": "limit",
            }
            try:
                sl_resp = await self._repo.post_order(sl_payload)
                sl_uuid = sl_resp.uuid
                timeout_sec = max(1.0, float(self._config.sl_limit_order_timeout_sec))
                deadline = time.monotonic() + timeout_sec
                filled = False
                order_info = None
                _sl_poll_err = 0
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.5)
                    try:
                        order_info = await self._repo.get_order(sl_uuid)
                        _sl_poll_err = 0
                        state = getattr(order_info, "state", None) or ""
                        if state in ("done", "cancel"):
                            filled = state == "done"
                            break
                    except Exception:
                        _sl_poll_err += 1
                        if _sl_poll_err >= 3:
                            break
                        await asyncio.sleep(0.3)
                if not filled:
                    # 폴링 오류 누적 시 취소 전 상태 재확인
                    if _sl_poll_err >= 3:
                        try:
                            _recheck = await self._repo.get_order(sl_uuid)
                            if getattr(_recheck, "state", None) == "done":
                                filled = True
                                order_info = _recheck
                        except Exception:
                            pass
                    if not filled:
                        try:
                            await self._repo.delete_order(sl_uuid)
                        except Exception:
                            pass
                if filled:
                    _avg = getattr(order_info, "avg_price", None) if order_info is not None else None
                    fill_price_val = float(_avg) if _avg else sl_limit_price
                    gross = (fill_price_val - entry) * qty
                    fee = (entry + fill_price_val) * qty * max(0.0, float(self._config.fee_rate))
                    await self._log(
                        log_path,
                        {
                            "ts": time.time(),
                            "market": market,
                            "status": "sell_sent",
                            "reason": reason,
                            "entry_trigger": entry_trigger,
                            "order_uuid": sl_uuid,
                            "entry": entry,
                            "price": fill_price_val,
                            "sold_qty": qty,
                            "pnl_pct": (fill_price_val - entry) / entry,
                            "gross_pnl_krw_est": gross,
                            "fee_krw_est": fee,
                            "net_pnl_krw_est": gross - fee,
                            "peak": peak,
                            "drawdown_pct": drawdown_pct,
                            "tp_pct": applied_tp_pct,
                            "sl_pct": dynamic_sl_pct if dynamic_sl_pct is not None else self._config.stop_loss_pct,
                            "atr": atr_value,
                            "dynamic_sl_pct": dynamic_sl_pct,
                            "dynamic_trailing_start_pct": dynamic_trailing_start_pct,
                            "dynamic_trailing_stop_pct": dynamic_trailing_stop_pct,
                            "time_stop_hold_sec": applied_time_stop_hold_sec,
                            "time_stop_pnl_pct": applied_time_stop_pnl_pct,
                            "entry_score": entry_score,
                            "score_tier": score_tier,
                            "exit_order_mode": "sl_limit",
                        },
                    )
                    return True
                # 미체결: 시장가 폴백으로 낙하 (-0.8% 도달 시 반드시 청산 보장)
                await self._log(
                    log_path,
                    {
                        "ts": time.time(),
                        "market": market,
                        "status": "sl_limit_timeout_fallback",
                        "reason": reason,
                        "sl_limit_price": sl_limit_price,
                    },
                )
            except Exception as err:
                await self._log(
                    log_path,
                    {
                        "ts": time.time(),
                        "market": market,
                        "status": "sl_limit_fail",
                        "reason": reason,
                        "error": str(err),
                    },
                )
            # SL 지정가 미체결/실패 → 시장가 폴백 (fall through, 반드시 청산)

        if self._config.exit_order_mode == "market":
            payload = {
                "market": market,
                "side": "ask",
                "volume": f"{qty:.8f}",
                "ord_type": "market",
            }
        else:
            payload = {
                "market": market,
                "side": "ask",
                "volume": f"{qty:.8f}",
                "price": self._format_price(price),
                "ord_type": "limit",
            }
        if self._config.dry_run:
            await self._log(
                log_path,
                {
                    "ts": time.time(),
                    "market": market,
                    "status": "dry_run",
                    "reason": reason,
                    "entry_trigger": entry_trigger,
                    "payload": payload,
                    "entry": entry,
                    "price": price,
                    "sold_qty": qty,
                    "pnl_pct": pnl_pct,
                    "gross_pnl_krw_est": gross_pnl_krw_est,
                    "fee_krw_est": fee_krw_est,
                    "net_pnl_krw_est": net_pnl_krw_est,
                    "peak": peak,
                    "drawdown_pct": drawdown_pct,
                    "tp_pct": applied_tp_pct if applied_tp_pct is not None else self._config.take_profit_pct,
                    "sl_pct": dynamic_sl_pct if dynamic_sl_pct is not None else self._config.stop_loss_pct,
                    "trailing_start_pct": (
                        dynamic_trailing_start_pct
                        if dynamic_trailing_start_pct is not None
                        else self._config.trailing_start_pct
                    ),
                    "trailing_stop_pct": (
                        dynamic_trailing_stop_pct
                        if dynamic_trailing_stop_pct is not None
                        else self._config.trailing_stop_pct
                    ),
                    "atr": atr_value,
                    "dynamic_sl_pct": dynamic_sl_pct,
                    "dynamic_trailing_start_pct": dynamic_trailing_start_pct,
                    "dynamic_trailing_stop_pct": dynamic_trailing_stop_pct,
                    "time_stop_hold_sec": applied_time_stop_hold_sec,
                    "time_stop_pnl_pct": applied_time_stop_pnl_pct,
                    "entry_score": entry_score,
                    "score_tier": score_tier,
                    "exit_order_mode": self._config.exit_order_mode,
                },
            )
            return True
        try:
            resp = await self._repo.post_order(payload)
            await self._log(
                log_path,
                {
                    "ts": time.time(),
                    "market": market,
                    "status": "sell_sent",
                    "reason": reason,
                    "entry_trigger": entry_trigger,
                    "order_uuid": resp.uuid,
                    "entry": entry,
                    "price": price,
                    "sold_qty": qty,
                    "pnl_pct": pnl_pct,
                    "gross_pnl_krw_est": gross_pnl_krw_est,
                    "fee_krw_est": fee_krw_est,
                    "net_pnl_krw_est": net_pnl_krw_est,
                    "peak": peak,
                    "drawdown_pct": drawdown_pct,
                    "tp_pct": applied_tp_pct if applied_tp_pct is not None else self._config.take_profit_pct,
                    "sl_pct": dynamic_sl_pct if dynamic_sl_pct is not None else self._config.stop_loss_pct,
                    "trailing_start_pct": (
                        dynamic_trailing_start_pct
                        if dynamic_trailing_start_pct is not None
                        else self._config.trailing_start_pct
                    ),
                    "trailing_stop_pct": (
                        dynamic_trailing_stop_pct
                        if dynamic_trailing_stop_pct is not None
                        else self._config.trailing_stop_pct
                    ),
                    "atr": atr_value,
                    "dynamic_sl_pct": dynamic_sl_pct,
                    "dynamic_trailing_start_pct": dynamic_trailing_start_pct,
                    "dynamic_trailing_stop_pct": dynamic_trailing_stop_pct,
                    "time_stop_hold_sec": applied_time_stop_hold_sec,
                    "time_stop_pnl_pct": applied_time_stop_pnl_pct,
                    "entry_score": entry_score,
                    "score_tier": score_tier,
                    "exit_order_mode": self._config.exit_order_mode,
                },
            )
            return True
        except Exception as err:
            await self._log(
                log_path,
                {
                    "ts": time.time(),
                    "market": market,
                    "status": "sell_fail",
                    "reason": reason,
                    "entry_trigger": entry_trigger,
                    "error": str(err),
                    "entry": entry,
                    "price": price,
                    "sold_qty": qty,
                    "pnl_pct": pnl_pct,
                    "gross_pnl_krw_est": gross_pnl_krw_est,
                    "fee_krw_est": fee_krw_est,
                    "net_pnl_krw_est": net_pnl_krw_est,
                    "peak": peak,
                    "drawdown_pct": drawdown_pct,
                    "exit_order_mode": self._config.exit_order_mode,
                },
            )
            return False

    async def _cancel_waiting_ask_orders(self, market: str, log_path: str) -> None:
        try:
            open_orders = await self._repo.get_open_orders(market=market)
        except Exception as err:
            await self._log(
                log_path,
                {
                    "ts": time.time(),
                    "market": market,
                    "status": "cancel_check_fail",
                    "error": str(err),
                },
            )
            return
        for item in open_orders:
            if item.get("market") != market:
                continue
            if item.get("side") != "ask":
                continue
            state = item.get("state")
            if state not in (None, "wait", "watch"):
                continue
            uuid_value = item.get("uuid")
            if not uuid_value:
                continue
            try:
                await self._repo.delete_order(uuid_value)
                await self._log(
                    log_path,
                    {
                        "ts": time.time(),
                        "market": market,
                        "status": "cancel_sent",
                        "order_uuid": uuid_value,
                    },
                )
            except Exception as err:
                await self._log(
                    log_path,
                    {
                        "ts": time.time(),
                        "market": market,
                        "status": "cancel_fail",
                        "order_uuid": uuid_value,
                        "error": str(err),
                    },
                )

    async def _process_position(
        self,
        pos: dict,
        prices: dict[str, float],
        log_path: str,
    ) -> "tuple[str, float, float, float, float] | None":
        """포지션 1개를 독립적으로 평가·청산하는 코루틴. asyncio.gather로 병렬 실행."""
        market = pos["market"]
        entry_trigger = self._entry_trigger_by_market.get(market, "unknown")
        now_ts = time.time()
        if entry_trigger == "unknown":
            # [2026-04-25] Grace period: main_agent는 주문 체결 후 trades.jsonl에 기록하기까지
            #   최대 수 초~수십 초 지연이 발생할 수 있음 (loop_latency).
            #   이 창에서 monitor가 포지션을 "unknown"으로 처리하면 잔존 포지션 오인 위험.
            #   → 15초 유예를 두고 trades.jsonl 기록을 기다린 후 재판단.
            first_seen = self._first_seen_ts.get(market)
            if first_seen is None:
                # 이번 루프에서 처음 발견 → _first_seen_ts에 기록하고 대기
                self._first_seen_ts[market] = now_ts
                return None
            grace_elapsed = now_ts - first_seen
            if grace_elapsed < 15.0:
                # 15초 미경과 → 대기 (trades.jsonl 기록 기다리는 중)
                return None
            # 15초 경과 후에도 unknown이면 skip_unknown_positions 설정에 따라 처리
            if self._config.skip_unknown_positions:
                return None
        qty = pos["qty"]
        entry = pos["avg_buy"]
        price = prices.get(market)
        if not price:
            return None
        pnl = (price - entry) / entry
        peak = self._peak_price.get(market, price)
        if price > peak:
            peak = price
        self._peak_price[market] = peak
        drawdown = (price - peak) / peak if peak > 0 else 0.0
        now_ts = time.time()
        first_seen_ts = self._first_seen_ts.setdefault(market, now_ts)
        held_sec = max(0.0, now_ts - first_seen_ts)

        atr_value = None
        try:
            atr_value = await self._get_atr(market)
        except Exception:
            atr_value = None
        if self._config.use_trigger_exit_profile and entry_trigger == "sc10":
            take_profit_pct = self._config.sc10_take_profit_pct
            stop_loss_pct = self._config.sc10_stop_loss_pct
            trailing_start_pct = self._config.sc10_trailing_start_pct
            trailing_stop_pct = self._config.sc10_trailing_stop_pct
            time_stop_hold_sec = self._config.sc10_time_stop_max_hold_sec
            time_stop_pnl_pct = self._config.sc10_time_stop_max_pnl_pct
        elif self._config.use_trigger_exit_profile and entry_trigger in (
            "pullback", "pullback_tiny", "pullback_mini",
            "pullback_shallow", "pullback_mid", "pullback_deep",
        ):
            # [2026-05-02 v3.5] 5단계 Depth Tier별 TP/SL 적용
            #   trailing/time_stop_pnl_pct는 공통 pullback 설정 사용
            if entry_trigger == "pullback_tiny":
                take_profit_pct = self._config.pullback_tiny_take_profit_pct
                stop_loss_pct = self._config.pullback_tiny_stop_loss_pct
                time_stop_hold_sec = self._config.pullback_tiny_time_stop_max_hold_sec
            elif entry_trigger == "pullback_mini":
                take_profit_pct = self._config.pullback_mini_take_profit_pct
                stop_loss_pct = self._config.pullback_mini_stop_loss_pct
                time_stop_hold_sec = self._config.pullback_mini_time_stop_max_hold_sec
            elif entry_trigger == "pullback_shallow":
                take_profit_pct = self._config.pullback_shallow_take_profit_pct
                stop_loss_pct = self._config.pullback_shallow_stop_loss_pct
                time_stop_hold_sec = self._config.pullback_shallow_time_stop_max_hold_sec
            elif entry_trigger == "pullback_deep":
                take_profit_pct = self._config.pullback_deep_take_profit_pct
                stop_loss_pct = self._config.pullback_deep_stop_loss_pct
                time_stop_hold_sec = self._config.pullback_deep_time_stop_max_hold_sec
            else:
                # pullback_mid 또는 레거시 "pullback" → mid 설정 적용
                take_profit_pct = self._config.pullback_mid_take_profit_pct
                stop_loss_pct = self._config.pullback_mid_stop_loss_pct
                time_stop_hold_sec = self._config.pullback_mid_time_stop_max_hold_sec
            trailing_start_pct = self._config.pullback_trailing_start_pct
            trailing_stop_pct = self._config.pullback_trailing_stop_pct
            time_stop_pnl_pct = self._config.pullback_time_stop_max_pnl_pct
        elif self._config.use_trigger_exit_profile and entry_trigger == "breakout":
            take_profit_pct = self._config.breakout_take_profit_pct
            stop_loss_pct = self._config.breakout_stop_loss_pct
            trailing_start_pct = self._config.breakout_trailing_start_pct
            trailing_stop_pct = self._config.breakout_trailing_stop_pct
            time_stop_hold_sec = self._config.breakout_time_stop_max_hold_sec
            time_stop_pnl_pct = self._config.breakout_time_stop_max_pnl_pct
        else:
            take_profit_pct = self._config.take_profit_pct
            stop_loss_pct = self._config.stop_loss_pct
            trailing_start_pct = self._config.trailing_start_pct
            trailing_stop_pct = self._config.trailing_stop_pct
            time_stop_hold_sec = self._config.time_stop_max_hold_sec
            time_stop_pnl_pct = self._config.time_stop_max_pnl_pct
        entry_score = self._entry_score_by_market.get(market)
        score_tier = self._score_tier(entry_score)
        if self._config.score_hold_extension_enabled and score_tier in {"mid", "high"}:
            if score_tier == "high":
                hold_mult = max(1.0, self._config.score_hold_high_mult)
                pnl_mult = max(1.0, self._config.score_pnl_high_mult)
            else:
                hold_mult = max(1.0, self._config.score_hold_mid_mult)
                pnl_mult = max(1.0, self._config.score_pnl_mid_mult)
            time_stop_hold_sec = min(
                self._config.score_hold_max_sec,
                max(time_stop_hold_sec, time_stop_hold_sec * hold_mult),
            )
            time_stop_pnl_pct = max(time_stop_pnl_pct, time_stop_pnl_pct * pnl_mult)
        dynamic_sl_pct = stop_loss_pct
        dynamic_trailing_start_pct = trailing_start_pct
        dynamic_trailing_stop_pct = trailing_stop_pct
        if atr_value is not None and entry > 0:
            atr_pct = atr_value / entry
            dynamic_sl_pct = max(
                stop_loss_pct,
                self._config.atr_stop_mult * atr_pct,
            )
            if self._config.max_dynamic_sl_pct > 0:
                dynamic_sl_pct = min(dynamic_sl_pct, self._config.max_dynamic_sl_pct)
            dynamic_trailing_start_pct = max(
                trailing_start_pct,
                self._config.atr_trailing_start_mult * atr_pct,
            )
            dynamic_trailing_stop_pct = max(
                trailing_stop_pct,
                self._config.atr_trailing_stop_mult * atr_pct,
            )

        # [2026-04-27] 진입 보호 구간 타이트 SL
        #   진입 후 entry_protection_sec 이내에는 SL에 entry_protection_sl_mult를 곱해 타이트하게 운용.
        #   빠른 역방향 진입(진입 직후 SL) 시 손실 최소화.
        #   ORCA 00:53: 진입 직후 10분 내 -1.8% SL → 보호구간(예: 120s)에선 -0.9%에서 컷.
        if (
            self._config.entry_protection_sec > 0
            and self._config.entry_protection_sl_mult > 0
            and held_sec < self._config.entry_protection_sec
        ):
            dynamic_sl_pct = dynamic_sl_pct * self._config.entry_protection_sl_mult

        partial_taken = self._partial_taken.get(market, False)
        if (
            self._config.use_trigger_exit_profile
            and entry_trigger in (
                "pullback", "pullback_tiny", "pullback_mini",
                "pullback_shallow", "pullback_mid", "pullback_deep",
            )
            and self._config.pullback_partial_take_enabled
            and not partial_taken
            and pnl >= self._config.pullback_partial_take_pct
        ):
            if self._config.pullback_partial_take_full_close:
                await self._sell(
                    market=market,
                    qty=qty,
                    price=price,
                    reason="partial_take_full_close",
                    log_path=log_path,
                    entry=entry,
                    entry_trigger=entry_trigger,
                    pnl_pct=pnl,
                    peak=peak,
                    drawdown_pct=drawdown,
                    atr_value=atr_value,
                    dynamic_sl_pct=dynamic_sl_pct,
                    dynamic_trailing_start_pct=dynamic_trailing_start_pct,
                    dynamic_trailing_stop_pct=dynamic_trailing_stop_pct,
                    applied_tp_pct=take_profit_pct,
                    applied_time_stop_hold_sec=time_stop_hold_sec,
                    applied_time_stop_pnl_pct=time_stop_pnl_pct,
                    entry_score=entry_score,
                    score_tier=score_tier,
                )
                self._partial_taken.pop(market, None)
                return None
            partial_ratio = max(0.0, min(0.95, self._config.pullback_partial_take_ratio))
            partial_qty = max(0.0, qty * partial_ratio)
            if partial_qty > 0:
                partial_ok = await self._sell(
                    market=market,
                    qty=partial_qty,
                    price=price,
                    reason="partial_take_profit",
                    log_path=log_path,
                    entry=entry,
                    entry_trigger=entry_trigger,
                    pnl_pct=pnl,
                    peak=peak,
                    drawdown_pct=drawdown,
                    atr_value=atr_value,
                    dynamic_sl_pct=dynamic_sl_pct,
                    dynamic_trailing_start_pct=dynamic_trailing_start_pct,
                    dynamic_trailing_stop_pct=dynamic_trailing_stop_pct,
                    applied_tp_pct=take_profit_pct,
                    applied_time_stop_hold_sec=time_stop_hold_sec,
                    applied_time_stop_pnl_pct=time_stop_pnl_pct,
                    entry_score=entry_score,
                    score_tier=score_tier,
                )
                if partial_ok:
                    self._partial_taken[market] = True
                    partial_taken = True

        reason = None
        # [2026-05-02 v3.5] Peak-Too-Fast 즉시 컷
        #   진입 후 peak_too_fast_check_sec 시점의 peak이 peak_too_fast_min_pnl 미만이면
        #   "이미 반등이 끝난 신호"로 판단해 즉시 청산. 14건 분석에서 Peak<70s 거래는 100% 패배.
        #   (pullback 계열 진입에만 적용 — unknown/이전 세션 포지션은 보호)
        peak_pnl = (peak - entry) / entry if entry > 0 else 0.0
        if (
            self._config.peak_too_fast_enabled
            and not partial_taken
            and entry_trigger in (
                "pullback", "pullback_tiny", "pullback_mini",
                "pullback_shallow", "pullback_mid", "pullback_deep",
            )
            and held_sec >= float(self._config.peak_too_fast_check_sec)
            and peak_pnl < float(self._config.peak_too_fast_min_pnl)
        ):
            reason = "peak_too_fast"
        if reason is None and not partial_taken and pnl >= take_profit_pct:
            reason = "take_profit"
        elif reason is None and pnl <= -dynamic_sl_pct:
            reason = "stop_loss"
        else:
            trailing_stop_eval_pct = dynamic_trailing_stop_pct
            if partial_taken and entry_trigger in ("pullback", "pullback_shallow", "pullback_mid", "pullback_deep"):
                # [F4] 음수 허용: -0.001 이면 본전 -0.1%까지 내려가도 보유 (1 tick 슬리피지 흡수).
                # 기존: max(0.0, ...) 로 음수 입력해도 0(본전선)으로 클립 → 즉시 강제 청산 발생.
                post_partial_stop_pct = max(
                    -0.05, float(self._config.pullback_post_partial_stop_pct)
                )
                if pnl <= post_partial_stop_pct:
                    reason = "post_partial_stop"
                post_partial_trail = max(
                    0.0, float(self._config.pullback_post_partial_trailing_stop_pct)
                )
                if post_partial_trail > 0:
                    trailing_stop_eval_pct = min(
                        trailing_stop_eval_pct, post_partial_trail
                    )
            if reason is None and self._config.trailing_enabled and (peak - entry) / entry >= dynamic_trailing_start_pct:
                drawdown = (price - peak) / peak
                if drawdown <= -trailing_stop_eval_pct:
                    reason = "trailing_stop"
        if (
            reason is None
            and self._config.time_stop_enabled
            and held_sec >= time_stop_hold_sec
            and pnl <= time_stop_pnl_pct
        ):
            reason = "time_stop"
        if reason:
            await self._sell(
                market=market,
                qty=qty,
                price=price,
                reason=reason,
                log_path=log_path,
                entry=entry,
                entry_trigger=entry_trigger,
                pnl_pct=pnl,
                peak=peak,
                drawdown_pct=drawdown,
                atr_value=atr_value,
                dynamic_sl_pct=dynamic_sl_pct,
                dynamic_trailing_start_pct=dynamic_trailing_start_pct,
                dynamic_trailing_stop_pct=dynamic_trailing_stop_pct,
                applied_tp_pct=take_profit_pct,
                applied_time_stop_hold_sec=time_stop_hold_sec,
                applied_time_stop_pnl_pct=time_stop_pnl_pct,
                entry_score=entry_score,
                score_tier=score_tier,
            )
        else:
            await self._log(
                log_path,
                {
                    "ts": time.time(),
                    "market": market,
                    "status": "hold",
                    "pnl_pct": pnl,
                    "price": price,
                    "entry": entry,
                    "entry_trigger": entry_trigger,
                    "entry_score": entry_score,
                    "score_tier": score_tier,
                    "use_pullback_profile": (
                        self._config.use_trigger_exit_profile
                        and entry_trigger in ("pullback", "pullback_shallow", "pullback_mid", "pullback_deep")
                    ),
                    "partial_taken": partial_taken,
                    "held_sec": held_sec,
                    "atr": atr_value,
                    "take_profit_pct": take_profit_pct,
                    "dynamic_sl_pct": dynamic_sl_pct,
                    "dynamic_trailing_start_pct": dynamic_trailing_start_pct,
                    "dynamic_trailing_stop_pct": dynamic_trailing_stop_pct,
                    "time_stop_hold_sec": time_stop_hold_sec,
                    "time_stop_pnl_pct": time_stop_pnl_pct,
                },
            )
        return (market, pnl, peak, drawdown, price)

    async def run(self) -> None:
        os.makedirs(self._config.log_dir, exist_ok=True)
        log_path = str(Path(self._config.log_dir) / "monitor_events.jsonl")
        closed_orders_log_path = str(Path(self._config.log_dir) / "closed_orders.jsonl")
        trade_csv_path = str(Path(self._config.log_dir) / "trade_history.csv")
        trades_log_path = str(ROOT_DIR / "upbit_agent_v6" / "logs" / "trades.jsonl")
        # 재시작 시 기존 closed_orders.jsonl 에서 uuid 복원 (중복 방지)
        self._closed_orders_seen_uuids = self._bootstrap_closed_orders_uuids(
            closed_orders_log_path
        )
        print(
            f"[UpbitMonitor][closed_orders] bootstrap: {len(self._closed_orders_seen_uuids)} uuid(s) loaded",
            flush=True,
        )
        # trade_history.csv 누적: 기존 CSV pair_key 복원 후 closed_orders.jsonl 재처리
        self._csv_written_pair_keys = self._bootstrap_trade_history_csv(trade_csv_path)
        self._bootstrap_from_closed_orders(closed_orders_log_path, trade_csv_path)
        await self._sync_entry_triggers(trades_log_path, bootstrap=True)
        while True:
            await self._sync_entry_triggers(trades_log_path, bootstrap=False)
            try:
                positions = await self._load_positions()
            except UpbitApiError as err:
                if err.error_name == "no_authorization_ip":
                    print(
                        "[UpbitMonitor] auth failed: no_authorization_ip. "
                        "Register current public IP in Upbit API key whitelist and retrying in 10s.",
                        flush=True,
                    )
                    await self._log(
                        log_path,
                        {
                            "ts": time.time(),
                            "status": "auth_error",
                            "error_name": err.error_name,
                            "error": str(err),
                        },
                    )
                    await asyncio.sleep(10.0)
                    continue
                raise
            markets = [p["market"] for p in positions]
            prices = await self._current_trade_prices(markets)
            active_markets = set(markets)
            self._peak_price = {
                market: peak
                for market, peak in self._peak_price.items()
                if market in active_markets
            }
            self._first_seen_ts = {
                market: ts
                for market, ts in self._first_seen_ts.items()
                if market in active_markets
            }
            self._partial_taken = {
                market: flag
                for market, flag in self._partial_taken.items()
                if market in active_markets
            }
            self._entry_score_by_market = {
                market: score
                for market, score in self._entry_score_by_market.items()
                if market in active_markets
            }
            # [2026-04-27] 포지션 청산 시 entry_trigger 캐시도 함께 제거.
            #   이전에는 _entry_trigger_by_market이 active_markets 필터링에서 누락되어,
            #   ORCA 청산(05:47) 후 재진입(00:53) 시 stale trigger('pullback_mid')가 남아
            #   grace period를 우회하고 Upbit stale avg_buy(1740) 기준으로 오TP 발동.
            #   → 청산 후 trigger를 지워야 재진입 시 "unknown"으로 인식하여 grace period 적용.
            self._entry_trigger_by_market = {
                market: trigger
                for market, trigger in self._entry_trigger_by_market.items()
                if market in active_markets
            }
            # 모든 포지션을 병렬로 처리 — 한 포지션의 _sell 블로킹이 다른 포지션에 영향 없음
            gather_results = await asyncio.gather(
                *[self._process_position(pos, prices, log_path) for pos in positions],
                return_exceptions=True,
            )
            summary_rows: list[tuple[str, float, float, float, float]] = []
            for result in gather_results:
                if isinstance(result, Exception):
                    print(f"[UpbitMonitor] _process_position error: {result}", flush=True)
                elif result is not None:
                    summary_rows.append(result)
            now_ts = time.time()
            if now_ts - self._last_summary_ts >= 5.0:
                if summary_rows:
                    summary_text = " | ".join(
                        "{} pnl={:+.2f}% peak={:.0f} dd={:+.2f}% px={:.0f}".format(
                            market,
                            pnl * 100.0,
                            peak,
                            drawdown * 100.0,
                            price,
                        )
                        for market, pnl, peak, drawdown, price in summary_rows[:5]
                    )
                else:
                    summary_text = "no_open_positions"
                print(f"[UpbitMonitor] summary {summary_text}", flush=True)
                self._last_summary_ts = now_ts
            if now_ts - self._last_heartbeat_log_ts >= self._config.heartbeat_log_sec:
                await self._log(
                    log_path,
                    {
                        "ts": now_ts,
                        "status": "heartbeat",
                        "open_positions": len(summary_rows),
                        "markets": [row[0] for row in summary_rows[:5]],
                    },
                )
                self._last_heartbeat_log_ts = now_ts
            # SC10 동적 파라미터 hot-reload (5분마다)
            self._reload_sc10_params()
            # 체결내역 폴링 (30초마다) — 수동청산 포함 모든 체결 기록 + CSV 누적
            if now_ts - self._last_closed_orders_poll_ts >= 30.0:
                await self._poll_closed_orders(closed_orders_log_path, trade_csv_path)
                self._last_closed_orders_poll_ts = now_ts
            await asyncio.sleep(self._config.interval_sec)


async def run_monitor() -> None:
    try:
        load_dotenv(dotenv_path=Path(__file__).resolve().parents[1] / ".env")
    except PermissionError:
        pass
    access_key = os.getenv("UPBIT_ACCESS_KEY", "")
    secret_key = os.getenv("UPBIT_SECRET_KEY", "")
    if not access_key or not secret_key:
        print("[UpbitMonitor] missing UPBIT_ACCESS_KEY/UPBIT_SECRET_KEY", flush=True)
        return
    log_dir_env = os.getenv("UPBIT_MONITOR_LOG_DIR", str(ROOT_DIR / "Monitoring_agent" / "logs"))
    log_dir_path = Path(log_dir_env)
    if not log_dir_path.is_absolute():
        log_dir_path = ROOT_DIR / log_dir_path
    cfg = MonitorConfig(
        interval_sec=float(os.getenv("UPBIT_MONITOR_INTERVAL_SEC", "0.5")),
        # [2026-05-02 v3.5] 14건 데이터 분포 적합 디폴트 (env로 override 가능)
        take_profit_pct=float(os.getenv("UPBIT_MONITOR_TP_PCT", "0.010")),
        stop_loss_pct=float(os.getenv("UPBIT_MONITOR_SL_PCT", "0.007")),
        trailing_start_pct=float(os.getenv("UPBIT_MONITOR_TRAIL_START_PCT", "0.005")),
        trailing_stop_pct=float(os.getenv("UPBIT_MONITOR_TRAIL_STOP_PCT", "0.004")),
        atr_enabled=os.getenv("UPBIT_MONITOR_ATR_ENABLED", "true").lower() == "true",
        atr_period=int(os.getenv("UPBIT_MONITOR_ATR_PERIOD", "14")),
        atr_candle_count=int(os.getenv("UPBIT_MONITOR_ATR_CANDLE_COUNT", "40")),
        atr_refresh_sec=float(os.getenv("UPBIT_MONITOR_ATR_REFRESH_SEC", "20")),
        atr_stop_mult=float(os.getenv("UPBIT_MONITOR_ATR_STOP_MULT", "1.0")),
        max_dynamic_sl_pct=float(os.getenv("UPBIT_MONITOR_MAX_DYNAMIC_SL_PCT", "0.012")),
        atr_trailing_start_mult=float(
            os.getenv("UPBIT_MONITOR_ATR_TRAIL_START_MULT", "2.0")
        ),
        atr_trailing_stop_mult=float(
            os.getenv("UPBIT_MONITOR_ATR_TRAIL_STOP_MULT", "1.2")
        ),
        heartbeat_log_sec=float(os.getenv("UPBIT_MONITOR_HEARTBEAT_LOG_SEC", "30")),
        exit_order_mode=os.getenv("UPBIT_MONITOR_EXIT_ORDER_MODE", "market").lower(),
        cancel_open_ask_before_sell=os.getenv(
            "UPBIT_MONITOR_CANCEL_OPEN_ASK_BEFORE_SELL", "true"
        ).lower()
        == "true",
        time_stop_enabled=os.getenv("UPBIT_MONITOR_TIME_STOP_ENABLED", "true").lower() == "true",
        time_stop_max_hold_sec=float(os.getenv("UPBIT_MONITOR_TIME_STOP_MAX_HOLD_SEC", "300")),
        time_stop_max_pnl_pct=float(os.getenv("UPBIT_MONITOR_TIME_STOP_MAX_PNL_PCT", "0.003")),
        use_trigger_exit_profile=os.getenv(
            "UPBIT_MONITOR_USE_TRIGGER_EXIT_PROFILE", "true"
        ).lower()
        == "true",
        breakout_take_profit_pct=float(os.getenv("UPBIT_MONITOR_BREAKOUT_TP_PCT", "0.015")),
        breakout_stop_loss_pct=float(os.getenv("UPBIT_MONITOR_BREAKOUT_SL_PCT", "0.01")),
        breakout_trailing_start_pct=float(
            os.getenv("UPBIT_MONITOR_BREAKOUT_TRAIL_START_PCT", "0.02")
        ),
        breakout_trailing_stop_pct=float(
            os.getenv("UPBIT_MONITOR_BREAKOUT_TRAIL_STOP_PCT", "0.01")
        ),
        breakout_time_stop_max_hold_sec=float(
            os.getenv("UPBIT_MONITOR_BREAKOUT_TIME_STOP_MAX_HOLD_SEC", "300")
        ),
        breakout_time_stop_max_pnl_pct=float(
            os.getenv("UPBIT_MONITOR_BREAKOUT_TIME_STOP_MAX_PNL_PCT", "0.003")
        ),
        # [2026-05-02 v3.5] pullback default 분포 적합
        pullback_take_profit_pct=float(os.getenv("UPBIT_MONITOR_PULLBACK_TP_PCT", "0.012")),
        pullback_stop_loss_pct=float(os.getenv("UPBIT_MONITOR_PULLBACK_SL_PCT", "0.007")),
        pullback_trailing_start_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_TRAIL_START_PCT", "0.005")
        ),
        pullback_trailing_stop_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_TRAIL_STOP_PCT", "0.004")
        ),
        pullback_time_stop_max_hold_sec=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_TIME_STOP_MAX_HOLD_SEC", "1200")
        ),
        pullback_time_stop_max_pnl_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_TIME_STOP_MAX_PNL_PCT", "0.01")
        ),
        pullback_partial_take_enabled=os.getenv(
            "UPBIT_MONITOR_PULLBACK_PARTIAL_TAKE_ENABLED", "true"
        ).lower()
        == "true",
        # [2026-05-02 v3.5] partial @+0.3% (70% 익절) + breakeven trail
        pullback_partial_take_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_PARTIAL_TAKE_PCT", "0.003")
        ),
        pullback_partial_take_ratio=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_PARTIAL_TAKE_RATIO", "0.70")
        ),
        pullback_partial_take_full_close=os.getenv(
            "UPBIT_MONITOR_PULLBACK_PARTIAL_TAKE_FULL_CLOSE", "false"
        ).lower()
        == "true",
        pullback_post_partial_stop_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_POST_PARTIAL_STOP_PCT", "0.001")
        ),
        pullback_post_partial_trailing_stop_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_POST_PARTIAL_TRAIL_STOP_PCT", "0.0")
        ),
        # [2026-05-02 v3.5] 5단계 Depth Tier별 환경변수 초기화 (Tiny/Mini 신규)
        pullback_tiny_take_profit_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_TINY_TP_PCT", "0.008")
        ),
        pullback_tiny_stop_loss_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_TINY_SL_PCT", "0.005")
        ),
        pullback_tiny_time_stop_max_hold_sec=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_TINY_TIME_STOP", "900")
        ),
        pullback_mini_take_profit_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_MINI_TP_PCT", "0.010")
        ),
        pullback_mini_stop_loss_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_MINI_SL_PCT", "0.005")
        ),
        pullback_mini_time_stop_max_hold_sec=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_MINI_TIME_STOP", "900")
        ),
        pullback_shallow_take_profit_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_SHALLOW_TP_PCT", "0.010")
        ),
        pullback_shallow_stop_loss_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_SHALLOW_SL_PCT", "0.005")
        ),
        pullback_shallow_time_stop_max_hold_sec=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_SHALLOW_TIME_STOP", "1200")
        ),
        pullback_mid_take_profit_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_MID_TP_PCT", "0.012")
        ),
        pullback_mid_stop_loss_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_MID_SL_PCT", "0.007")
        ),
        pullback_mid_time_stop_max_hold_sec=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_MID_TIME_STOP", "1800")
        ),
        pullback_deep_take_profit_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_DEEP_TP_PCT", "0.018")
        ),
        pullback_deep_stop_loss_pct=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_DEEP_SL_PCT", "0.010")
        ),
        pullback_deep_time_stop_max_hold_sec=float(
            os.getenv("UPBIT_MONITOR_PULLBACK_DEEP_TIME_STOP", "2700")
        ),
        sc10_take_profit_pct=float(os.getenv("UPBIT_MONITOR_SC10_TP_PCT", "0.012")),
        sc10_stop_loss_pct=float(os.getenv("UPBIT_MONITOR_SC10_SL_PCT", "0.012")),
        sc10_trailing_start_pct=float(os.getenv("UPBIT_MONITOR_SC10_TRAIL_START_PCT", "0.008")),
        sc10_trailing_stop_pct=float(os.getenv("UPBIT_MONITOR_SC10_TRAIL_STOP_PCT", "0.006")),
        sc10_time_stop_max_hold_sec=float(
            os.getenv("UPBIT_MONITOR_SC10_TIME_STOP_MAX_HOLD_SEC", "900")
        ),
        sc10_time_stop_max_pnl_pct=float(
            os.getenv("UPBIT_MONITOR_SC10_TIME_STOP_MAX_PNL_PCT", "0.008")
        ),
        score_hold_extension_enabled=os.getenv(
            "UPBIT_MONITOR_SCORE_HOLD_EXTENSION_ENABLED", "true"
        ).lower()
        == "true",
        score_mid_threshold=float(os.getenv("UPBIT_MONITOR_SCORE_MID_THRESHOLD", "55")),
        score_high_threshold=float(os.getenv("UPBIT_MONITOR_SCORE_HIGH_THRESHOLD", "70")),
        score_hold_mid_mult=float(os.getenv("UPBIT_MONITOR_SCORE_HOLD_MID_MULT", "1.35")),
        score_hold_high_mult=float(os.getenv("UPBIT_MONITOR_SCORE_HOLD_HIGH_MULT", "1.8")),
        score_pnl_mid_mult=float(os.getenv("UPBIT_MONITOR_SCORE_PNL_MID_MULT", "1.25")),
        score_pnl_high_mult=float(os.getenv("UPBIT_MONITOR_SCORE_PNL_HIGH_MULT", "1.6")),
        score_hold_max_sec=float(os.getenv("UPBIT_MONITOR_SCORE_HOLD_MAX_SEC", "86400")),
        fee_rate=float(os.getenv("UPBIT_MONITOR_FEE_RATE", "0.0005")),
        dry_run=os.getenv("UPBIT_MONITOR_DRY_RUN", "false").lower() == "true",
        log_dir=str(log_dir_path),
        tp_exit_mode=os.getenv("UPBIT_MONITOR_TP_EXIT_MODE", "market").lower(),
        tp_limit_order_timeout_sec=float(os.getenv("UPBIT_MONITOR_TP_LIMIT_TIMEOUT_SEC", "3.0")),
        sl_exit_mode=os.getenv("UPBIT_MONITOR_SL_EXIT_MODE", "market").lower(),
        sl_limit_order_timeout_sec=float(os.getenv("UPBIT_MONITOR_SL_LIMIT_TIMEOUT_SEC", "5.0")),
        # [F3] partial_take 지정가 모드 + timeout
        partial_exit_mode=os.getenv("UPBIT_MONITOR_PARTIAL_EXIT_MODE", "market").lower(),
        partial_limit_order_timeout_sec=float(os.getenv("UPBIT_MONITOR_PARTIAL_LIMIT_TIMEOUT_SEC", "2.0")),
        trailing_enabled=os.getenv("UPBIT_MONITOR_TRAILING_ENABLED", "true").lower() not in ("false", "0"),
        # [2026-04-25] unknown 포지션 skip: loop_latency 구간 오진입 방어
        #   True → 15초 grace period 경과 후에도 trades.jsonl에 없으면 모니터링 제외
        #   False(기본) → 15초 grace period 후 전 세션 포지션으로 간주하여 모니터링 계속
        skip_unknown_positions=os.getenv("UPBIT_MONITOR_SKIP_UNKNOWN_POSITIONS", "false").lower() == "true",
        # [2026-04-27] 진입 보호 구간 타이트 SL
        #   진입 직후 N초 이내에는 SL을 평상시 × mult 로 타이트하게 적용.
        #   0=비활성(기본). e.g., 120초 보호, 50% 타이트 → -0.9% 손절(pullback_mid -1.8% 기준)
        entry_protection_sec=float(os.getenv("UPBIT_MONITOR_ENTRY_PROTECTION_SEC", "0.0")),
        entry_protection_sl_mult=float(os.getenv("UPBIT_MONITOR_ENTRY_PROTECTION_SL_MULT", "0.5")),
        # [2026-05-02 v3.5] Peak-Too-Fast 즉시 컷
        #   Peak<70s 거래 5/5 패배(MANTRA 1s, ARKM 0s, ORCA 14s, KNC 39s, KNC 62s) 데이터 기반
        peak_too_fast_enabled=os.getenv("UPBIT_MONITOR_PEAK_TOO_FAST_ENABLED", "true").lower() == "true",
        peak_too_fast_check_sec=float(os.getenv("UPBIT_MONITOR_PEAK_TOO_FAST_CHECK_SEC", "60.0")),
        peak_too_fast_min_pnl=float(os.getenv("UPBIT_MONITOR_PEAK_TOO_FAST_MIN_PNL", "0.001")),
    )
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        detected_ip = None
        try:
            async with session.get("https://api.ipify.org?format=json") as r:
                payload = await r.json()
                detected_ip = payload.get("ip")
        except Exception:
            detected_ip = None
        repo = UpbitRestRepository(
            base_url="https://api.upbit.com",
            access_key=access_key,
            secret_key=secret_key,
            rate_limiter=TokenBucket(8, 8),
            session=session,
        )
        monitor = PositionMonitor(repo, cfg)
        if detected_ip:
            print(f"[UpbitMonitor] detected public ip={detected_ip}", flush=True)
        try:
            await repo.get_accounts()
            print("[UpbitMonitor] private authentication: success", flush=True)
        except UpbitApiError as err:
            print(
                "[UpbitMonitor] private authentication: failed ({})".format(str(err)),
                flush=True,
            )
            if err.error_name == "no_authorization_ip":
                print(
                    "[UpbitMonitor] guidance: add your current public IP to Upbit API whitelist.",
                    flush=True,
                )
                if detected_ip:
                    print(
                        f"[UpbitMonitor] whitelist this IP in Upbit: {detected_ip}",
                        flush=True,
                    )
        print(
            "[UpbitMonitor] started interval={} tp={} sl={} trailing_start={} trailing_stop={} "
            "atr(enabled={} period={} refresh={} stop_mult={} max_dyn_sl={} trail_start_mult={} trail_stop_mult={}) "
            "exit_mode={} cancel_open_ask={} time_stop(enabled={} max_hold={}s max_pnl={}%) "
            "trigger_profile(enabled={} pb_tp={} pb_sl={} pb_trail_start={} pb_trail_stop={} "
            "pb_time_stop={}s/{}% pb_partial={}@{}%) "
            "breakout_profile(tp={} sl={} trail_start={} trail_stop={} time_stop={}s/{}%) "
            "score_hold(enabled={} mid>= {} high>= {} hold_mult={}/{} pnl_mult={}/{} hold_cap={}s) "
            "fee_rate={} dry_run={}".format(
                cfg.interval_sec,
                cfg.take_profit_pct,
                cfg.stop_loss_pct,
                cfg.trailing_start_pct,
                cfg.trailing_stop_pct,
                cfg.atr_enabled,
                cfg.atr_period,
                cfg.atr_refresh_sec,
                cfg.atr_stop_mult,
                cfg.max_dynamic_sl_pct,
                cfg.atr_trailing_start_mult,
                cfg.atr_trailing_stop_mult,
                cfg.exit_order_mode,
                cfg.cancel_open_ask_before_sell,
                cfg.time_stop_enabled,
                cfg.time_stop_max_hold_sec,
                cfg.time_stop_max_pnl_pct * 100.0,
                cfg.use_trigger_exit_profile,
                cfg.pullback_take_profit_pct,
                cfg.pullback_stop_loss_pct,
                cfg.pullback_trailing_start_pct,
                cfg.pullback_trailing_stop_pct,
                cfg.pullback_time_stop_max_hold_sec,
                cfg.pullback_time_stop_max_pnl_pct * 100.0,
                cfg.pullback_partial_take_ratio if cfg.pullback_partial_take_enabled else 0.0,
                cfg.pullback_partial_take_pct * 100.0,
                cfg.breakout_take_profit_pct,
                cfg.breakout_stop_loss_pct,
                cfg.breakout_trailing_start_pct,
                cfg.breakout_trailing_stop_pct,
                cfg.breakout_time_stop_max_hold_sec,
                cfg.breakout_time_stop_max_pnl_pct * 100.0,
                cfg.score_hold_extension_enabled,
                cfg.score_mid_threshold,
                cfg.score_high_threshold,
                cfg.score_hold_mid_mult,
                cfg.score_hold_high_mult,
                cfg.score_pnl_mid_mult,
                cfg.score_pnl_high_mult,
                cfg.score_hold_max_sec,
                cfg.fee_rate,
                cfg.dry_run,
            ),
            flush=True,
        )
        await monitor.run()


if __name__ == "__main__":
    asyncio.run(run_monitor())
