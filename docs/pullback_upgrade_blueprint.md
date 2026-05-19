# Pullback-Centric Upgrade Blueprint

## Goal

- Increase win rate and net KRW PnL by shifting the strategy center from broad breakout attempts to pullback quality entries.
- Reduce over-filtering by replacing many hard filters with a compact score + guardrail approach.
- Keep implementation safe via phased rollout: `shadow -> soft gate -> hard gate`.

## Current Observations (from recent logs)

- Pullback has better expectancy than breakout in recent windows.
- Major skip bottlenecks are concentrated in pullback conditions:
  - `pullback_imbalance_low`
  - `pullback_imbalance_high`
  - `pullback_cvd10_low`
  - `pullback_cvd_slope_low`
  - `pullback_pa_low`
- AI model report is near-random level (AUC around 0.5), so it should not be used as hard gate yet.

## Design Principles

1. Fewer hard filters, stronger quality score.
2. Guardrails remain strict:
   - stale data block
   - spread hard cap
   - slippage block
   - max chase block
3. Pullback-first capital allocation.
4. Longer hold only for high-quality entries.

## Target Architecture

### 1) Entry Scoring (rule-based first)

- Build `entry_score` in range `0..100` using:
  - `spread_pct` (penalty)
  - `trade_imbalance` (both low and overheating penalties)
  - `obp`
  - `pa`
  - `cvd_10s`, `cvd_slope_30s`
  - `pct_change_60s`, `chase_pct`
  - trigger bonus (`pullback` slight bonus)

- Hard pass remains independent of score:
  - stale data guard
  - spread hard cap
  - slippage/chase fat-finger guards

### 2) Pullback-Heavy Routing

- Add profile mode to prioritize pullback:
  - looser pullback entry thresholds
  - stricter breakout confirmation thresholds
  - optional cooldown increase for breakout after consecutive losses

### 3) Score-Aware Exit

- Already started in monitor:
  - high score -> longer `time_stop_hold_sec`, relaxed `time_stop_pnl_pct`
- Next:
  - score-aware partial take ratio
  - score-aware trailing activation

### 4) ML Upgrade Path (after data quality)

- Rebuild dataset with robust labels:
  - fee-adjusted net KRW pnl label
  - first exit + full lifecycle labels
- Use time-based validation only.
- Deploy order:
  - shadow only
  - soft gate (size modulation)
  - hard gate only if stable lift confirmed

## Metrics to Track Every Cycle

- Execution:
  - `order_sent` count, fill count
  - trigger mix (`pullback` vs `breakout`)
- Quality:
  - win rate by trigger
  - avg/median `pnl_pct` by trigger
  - net KRW sum
- Bottlenecks:
  - top skip reasons by window (30m/60m/120m)
  - especially pullback low/high imbalance pair

## Rollout Plan

### Phase A (Now)

- Pullback-heavy profile + compact score visibility in logs.
- Keep AI gate disabled (`--no-ai-gate`) for safety.

### Phase B

- Add rule-score gate in `main_agent`:
  - shadow mode logging first
  - soft gate after 1-2 days of stability

### Phase C

- Retrain ML with updated data and compare against rule-score baseline.
- Keep whichever gives better net KRW with controlled drawdown.

## Immediate Implementation Order

1. Add/activate pullback-heavy profile in run script.
2. Add rule-based entry score calculator in `main_agent` and log only (shadow).
3. Add score threshold soft gate for pullback only.
4. Re-evaluate 9h/24h windows and adjust thresholds with minimal changes.
