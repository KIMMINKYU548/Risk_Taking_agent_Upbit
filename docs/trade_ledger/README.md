# 거래원장 (Trade Ledger)

자동 생성되는 전문 거래원장 CSV. 매일 KST 00:05에 전날 거래를 누적 기록한다.

---

## 파일 구조

```
docs/trade_ledger/
├── trade_ledger.csv   # 누적 거래원장 (날짜 내림차순)
└── README.md          # 이 문서
```

---

## CSV 컬럼 설명

### row_type

| 값 | 설명 |
|---|---|
| `COLUMN_GUIDE` | 컬럼 설명 행 (CSV 파일 최상단에 고정, 1번만 기록) |
| `TRADE` | 개별 거래 행 |
| `DAILY_SUMMARY` | 일별 요약 행 (해당 날짜 TRADE 행 직후에 위치) |

### 섹션 1 — 식별/시간

| 컬럼 | 설명 |
|---|---|
| `row_type` | TRADE / DAILY_SUMMARY |
| `trade_date` | 거래 날짜 (KST, YYYY-MM-DD) |
| `trade_id` | 당일 순번 (T001, T002, ...) |
| `order_uuid` | Upbit 주문 UUID |

### 섹션 2 — 종목

| 컬럼 | 설명 |
|---|---|
| `market` | KRW-XXX |
| `coin` | 코인 심볼 (XXX) |
| `coin_price_tier` | LOW(<300원) / MID(<1000원) / HIGH(1000원+) |

### 섹션 3 — 진입

| 컬럼 | 설명 |
|---|---|
| `entry_time_kst` | 매수 체결 시각 (HH:MM:SS) |
| `entry_price` | 매수 체결가 (원) |
| `entry_qty` | 매수 수량 |
| `entry_amount_krw` | 투자 원금 = 체결가 × 수량 (원) |
| `entry_trigger` | pullback / breakout / unknown |
| `pullback_type` | CLASSIC / SWING / AH-HA / N/A |
| `scenario_id` | 시나리오 ID (S0_BASE, S4_LOW_MOMO 등) |
| `zone` | 호가 구간 (ZONE1, NONE 등) |

### 섹션 4 — 진입 시점 지표 (데이터 분석/회귀용)

| 컬럼 | 설명 |
|---|---|
| `entry_rvi` | RVI (Relative Volume Index) |
| `entry_pct_60s` | 진입 직전 60초 가격 변화율 |
| `entry_cvd_10s` | CVD 10초 누적 |
| `entry_cvd_slope_30s` | CVD 30초 기울기 |
| `entry_obp` | Order Book Pressure (호가 압력) |
| `entry_trade_imbalance` | 체결 불균형 지수 |
| `entry_pullback_ratio` | 눌림 비율 (0~1) |
| `entry_rule_score` | 룰 기반 점수 (0~100) |
| `entry_segment_score` | 세그먼트 모델 점수 (0~1) |

### 섹션 5 — 청산

| 컬럼 | 설명 |
|---|---|
| `exit_time_kst` | 매도 체결 시각 (HH:MM:SS) |
| `exit_price` | 매도 체결가 (원) |
| `exit_reason` | take_profit / stop_loss / time_stop / partial_take / partial_take_full_close / manual_close |
| `hold_duration_min` | 보유 시간 (분) |
| `exit_order_mode` | market / limit |

### 섹션 6 — 손익 (P&L)

| 컬럼 | 설명 |
|---|---|
| `gross_pnl_krw` | 수수료 전 손익 (원) |
| `fee_krw` | 수수료 (원, Upbit 0.05%) |
| `net_pnl_krw` | 실손익 = gross - fee (원) |
| `pnl_pct` | 손익률 (%, entry 대비) |
| `win_loss` | WIN / LOSS / BREAKEVEN |

### 섹션 7 — 리스크 지표

| 컬럼 | 설명 |
|---|---|
| `peak_pnl_pct` | 포지션 중 최고 수익률 (%) |
| `drawdown_pct` | 최대 낙폭 (%) |
| `tp_pct` | TP 설정값 (%) |
| `sl_pct` | SL 설정값 (동적 SL 반영, %) |
| `risk_reward_ratio` | TP/SL 비율 |
| `atr` | ATR (평균 실제 범위) |

### 섹션 8 — 당일 누적 (Running Total)

| 컬럼 | 설명 |
|---|---|
| `daily_trade_num` | 당일 N번째 거래 |
| `daily_cumulative_pnl_krw` | 당일 누적 실손익 (원) |
| `daily_win_count` | 당일 누적 승리 수 |
| `daily_loss_count` | 당일 누적 손실 수 |

### DAILY_SUMMARY 전용 컬럼 — 일별 거래 요약

| 컬럼 | 설명 |
|---|---|
| `summary_total_trades` | 총 거래 수 |
| `summary_win_rate_pct` | 승률 (%). **R/R=1.88 기준 손익분기 승률 34.8%** |
| `summary_net_pnl_krw` | 당일 총 실손익 (원) |
| `summary_gross_pnl_krw` | 당일 총 수수료 전 손익 (원) |
| `summary_fee_krw` | 당일 총 수수료 (원) |
| `summary_avg_hold_min` | 평균 보유 시간 (분). <2분이면 진입 타이밍 불량 의심 |
| `summary_best_pnl_pct` | 최고 단건 수익률 (%) |
| `summary_worst_pnl_pct` | 최저 단건 손익률 (%) |
| `summary_max_drawdown_pct` | 최대 낙폭 (%) |
| `summary_avg_rule_score` | 평균 룰 스코어. >60 = 양질 진입 유지 |
| `summary_wins` / `summary_losses` | 승/패 건수 |

### 섹션 9 — 필터 차단 통계 (DAILY_SUMMARY 전용)

`decisions.jsonl` 에서 당일 skip/buy_sent 이벤트를 집계한 필터 진단 지표.

| 컬럼 | 설명 | 해석 가이드 |
|---|---|---|
| `filter_total_skip` | 당일 총 진입 차단(skip) 건수 | |
| `filter_entry_ratio_pct` | 진입 전환율 (%) = 진입건수 ÷ (진입+차단) × 100 | <0.1% = 시장 환경 불리 또는 필터 과도 |
| `filter_cvd_slope_low_pct` | CVD slope 낮아 차단된 비율 (%) | >60% = 약세장 or `cvd_slope_min` 완화 검토 |
| `filter_cvd10_low_pct` | CVD 10초 낮아 차단 비율 (%) | >30% = 단기 매수세 부족 |
| `filter_imbalance_low_pct` | 체결 불균형 낮아 차단 비율 (%) | >20% = 매도 체결 우세 구간 |
| `filter_not_ready_pct` | PULLBACK_WAIT 미달 차단 비율 (%) | >40% = 눌림목 형성 자체가 적은 상태 |
| `filter_spread_high_pct` | 스프레드 높아 차단 비율 (%) | >20% = 시장 유동성 저하 |
| `filter_ratio_shallow_pct` | 눌림목 너무 얕아 차단 비율 (%) | 높으면 `min_drop_pct` 완화 검토 |
| `filter_loss_cooldown_cnt` | 손실 쿨다운 차단 건수 | 클수록 연속 손실 후 재진입 억제 발동 |
| `filter_btc_block_cnt` | BTC 1분 급락 차단 건수 | 클수록 BTC 단기 급락 발생 |
| `filter_btc_block_trend_cnt` | BTC 중기 하락 레짐 차단 건수 | 클수록 하락장 자동 방어 작동 중 |

### COLUMN_GUIDE 행 전용 컬럼

CSV 파일 최상단(헤더 바로 아래)에 고정 배치되며, pandas 로드 시 `row_type=="COLUMN_GUIDE"` 로 필터링해 제외한다.

| 컬럼 | 설명 |
|---|---|
| `col_name` | 이 행이 설명하는 컬럼명 |
| `col_description` | 해당 컬럼의 의미·단위·해석 가이드 (`[섹션] [타입] 설명 예시:X ※참고`) |

---

## 실행 방법

```bash
# 어제 날짜 자동 처리 (기본값)
python scripts/generate_trade_ledger.py

# 특정 날짜 처리
python scripts/generate_trade_ledger.py --date 2026-04-13

# 특정 날짜부터 오늘까지 재처리
python scripts/generate_trade_ledger.py --from-date 2026-04-01

# 전체 재생성 (로그 전체 재처리)
python scripts/generate_trade_ledger.py --rebuild
```

## 자동 실행 등록 (launchd)

```bash
# 심볼릭 링크 생성
ln -sf "$(pwd)/scripts/com.risktaking.trade-ledger.daily.plist" \
    ~/Library/LaunchAgents/com.risktaking.trade-ledger.daily.plist

# 등록 (macOS 재부팅 후 자동 실행)
launchctl load ~/Library/LaunchAgents/com.risktaking.trade-ledger.daily.plist

# 즉시 수동 실행 테스트
launchctl start com.risktaking.trade-ledger.daily

# 실행 로그 확인
tail -f /tmp/com.risktaking.trade-ledger.daily.out.log
tail -f /tmp/com.risktaking.trade-ledger.daily.err.log

# 등록 해제
launchctl unload ~/Library/LaunchAgents/com.risktaking.trade-ledger.daily.plist
```

---

## pandas 분석 예시 코드

```python
import pandas as pd

# 로드 (COLUMN_GUIDE 행 제외)
df = pd.read_csv("docs/trade_ledger/trade_ledger.csv")
df = df[df["row_type"] != "COLUMN_GUIDE"]  # 컬럼 설명 행 제외

# 거래 행만 추출
trades = df[df["row_type"] == "TRADE"].copy()
trades["trade_date"] = pd.to_datetime(trades["trade_date"])
trades["pnl_pct"] = pd.to_numeric(trades["pnl_pct"], errors="coerce")
trades["net_pnl_krw"] = pd.to_numeric(trades["net_pnl_krw"], errors="coerce")
trades["entry_rvi"] = pd.to_numeric(trades["entry_rvi"], errors="coerce")
trades["hold_duration_min"] = pd.to_numeric(trades["hold_duration_min"], errors="coerce")

# 일별 요약만 추출
daily = df[df["row_type"] == "DAILY_SUMMARY"].copy()

# ── 기본 통계 ───────────────────────────────────────────
print("전체 거래 수:", len(trades))
print("전체 승률:", (trades["win_loss"] == "WIN").mean() * 100, "%")
print("누적 실손익:", trades["net_pnl_krw"].sum(), "원")
print("평균 보유 시간:", trades["hold_duration_min"].mean(), "분")

# ── 풀백 유형별 성과 ────────────────────────────────────
pb_stats = trades.groupby("pullback_type").agg(
    count=("pnl_pct", "count"),
    win_rate=("win_loss", lambda x: (x == "WIN").mean() * 100),
    avg_pnl_pct=("pnl_pct", "mean"),
    total_net_krw=("net_pnl_krw", "sum"),
).round(2)
print(pb_stats)

# ── 청산 사유별 분포 ────────────────────────────────────
exit_dist = trades.groupby("exit_reason")["pnl_pct"].agg(["count", "mean"]).round(2)
print(exit_dist)

# ── 진입 지표와 승패 상관관계 ───────────────────────────
feature_cols = [
    "entry_rvi", "entry_pct_60s", "entry_cvd_10s",
    "entry_pullback_ratio", "entry_rule_score", "entry_trade_imbalance"
]
trades["is_win"] = (trades["win_loss"] == "WIN").astype(int)
correlations = trades[feature_cols + ["is_win"]].corr()["is_win"].drop("is_win")
print("승패와 지표 상관관계:\n", correlations.sort_values(ascending=False))

# ── 시간대별 승률 ───────────────────────────────────────
trades["entry_hour"] = pd.to_datetime(
    trades["trade_date"].astype(str) + " " + trades["entry_time_kst"]
).dt.hour
hourly = trades.groupby("entry_hour")["is_win"].agg(["count", "mean"]).rename(
    columns={"mean": "win_rate"}
)
print(hourly)

# ── 저가 종목(LOW 티어) 별도 분석 ──────────────────────
low_tier = trades[trades["coin_price_tier"] == "LOW"]
print("LOW 티어 승률:", (low_tier["win_loss"] == "WIN").mean() * 100, "%")

# ── 누적 손익 곡선 시각화 ───────────────────────────────
import matplotlib.pyplot as plt

trades_sorted = trades.sort_values(["trade_date", "trade_id"])
trades_sorted["cumulative_pnl"] = trades_sorted["net_pnl_krw"].cumsum()

plt.figure(figsize=(14, 5))
plt.plot(trades_sorted["cumulative_pnl"].values)
plt.title("누적 실손익 곡선")
plt.xlabel("거래 순번")
plt.ylabel("누적 손익 (원)")
plt.grid(True)
plt.tight_layout()
plt.savefig("docs/trade_ledger/cumulative_pnl.png", dpi=150)
plt.show()
```

---

## 주요 분석 관점

| 분석 | 핵심 컬럼 |
|---|---|
| 전략 유형별 승률 | `pullback_type`, `win_loss` |
| 진입 지표와 수익 상관관계 | `entry_rvi`, `entry_pct_60s`, `entry_rule_score`, `pnl_pct` |
| 청산 패턴 분석 | `exit_reason`, `hold_duration_min`, `pnl_pct` |
| 저가 종목 특성 | `coin_price_tier`, `entry_obp`, `drawdown_pct` |
| 시간대별 성과 | `entry_time_kst`, `win_loss` |
| 리스크 대비 수익 | `risk_reward_ratio`, `peak_pnl_pct`, `drawdown_pct` |
| 당일 누적 성과 추이 | `daily_cumulative_pnl_krw`, `daily_win_count` |
| **필터 차단 진단** | `filter_total_skip`, `filter_entry_ratio_pct`, `filter_cvd_slope_low_pct` 등 |
| **BTC 레짐 영향 분석** | `filter_btc_block_cnt`, `filter_btc_block_trend_cnt` |

---

## 필터 차단 통계 pandas 예시

```python
# 일별 요약만 추출
daily = df[df["row_type"] == "DAILY_SUMMARY"].copy()

# 필터 통계 컬럼 숫자 변환
filter_cols = [
    "filter_total_skip", "filter_entry_ratio_pct",
    "filter_cvd_slope_low_pct", "filter_cvd10_low_pct",
    "filter_imbalance_low_pct", "filter_not_ready_pct",
    "filter_spread_high_pct", "filter_ratio_shallow_pct",
    "filter_loss_cooldown_cnt", "filter_btc_block_cnt", "filter_btc_block_trend_cnt",
]
for col in filter_cols:
    daily[col] = pd.to_numeric(daily[col], errors="coerce")

# 진입 전환율 트렌드
print(daily[["trade_date", "filter_entry_ratio_pct", "summary_win_rate_pct"]])

# 차단 사유 분포 (평균)
print(daily[["filter_cvd_slope_low_pct","filter_cvd10_low_pct",
             "filter_imbalance_low_pct","filter_not_ready_pct",
             "filter_spread_high_pct"]].mean())

# BTC 방어 필터 발동 현황
print(daily[["trade_date","filter_btc_block_cnt","filter_btc_block_trend_cnt"]])
```
