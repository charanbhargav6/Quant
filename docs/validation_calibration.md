# Validation Calibration Log

Tracks `tools/validator_calibration.py` false-pass rates (`noise`, `mined`) and edge detection power across batches per `EXECUTION_PLAN.md` §0.4.

## Baseline (`pre-audit-fixes` / `c757ab6`, Step 0.3)
- **`noise` (`n=15`):** `0/15` ROBUST (`0.0%`; stopped at `monte_carlo: 8, backtest: 7`)
- **`mined` (`n=9` in 90s budget):** `0/9` ROBUST (`0.0%`; stopped at `wfo: 6, monte_carlo: 3`)
- **`edge` (`drift=0.0002`, `n=15`):** `0/15` ROBUST (`0.0%`)
- **`edge` (`drift=0.0005`, `n=15`):** `0/15` ROBUST (`0.0%`; stopped at `sensitivity: 8, holdout: 6, multiple_testing: 1`)

## Post-Batch 1 (AST/Sandbox, Store, Causality)
- **`noise` (`n=15`):** `0/15` ROBUST (`0.0%`, 95% CI `[-0.0%, 20.4%]`; stopped at `monte_carlo: 8, backtest: 7`) — unchanged from baseline.
- **`mined` (`n=9`):** `0/9` ROBUST (`0.0%`, 95% CI `[0.0%, 29.9%]`; stopped at `wfo: 6, monte_carlo: 3`) — unchanged from baseline.

## Post-Batch 2 (Adapter-Boundary Swap Negation & Prop Validator)
- **`noise` (`n=15`):** `0/15` ROBUST (`0.0%`) — unchanged from baseline.
- **`mined` (`n=9`):** `0/9` ROBUST (`0.0%`) — unchanged from baseline.
- **`edge` (`drift=0.0005`, `n=15`):** `0/15` ROBUST (`0.0%`; stopped at `sensitivity: 8, holdout: 6, multiple_testing: 1`) — unchanged from baseline.

## Post-Batch 3 (Engine, Validation, Strategies, Report, Dashboard/UI, Portfolio/WFO)
- **`noise` (`n=15`):** `0/15` ROBUST (`0.0%`, 95% CI `[-0.0%, 20.4%]`; stopped at `monte_carlo: 8, backtest: 7`) — unchanged from baseline.
- **`mined` (`n=9`):** `0/9` ROBUST (`0.0%`, 95% CI `[0.0%, 29.9%]`; stopped at `wfo: 6, monte_carlo: 3`) — unchanged from baseline.
- **`mined` (`K=20` registered + `K=150` diverse noise trials):** `0/8` ROBUST (`3.8c` confirmed rejecting registered `K=150` noise trials).
- **`edge` (`drift=0.0005`, `n=15`):** `0/15` ROBUST (`0.0%`, 95% CI `[-0.0%, 20.4%]`; stopped at `sensitivity: 8, holdout: 6, multiple_testing: 1`) — unchanged from baseline.

## Post-Batch 4 (Cleanup, Rename/Shim, Helper Deduplication & Test Hygiene)
- **`noise` (`n=15`):** `0/15` ROBUST (`0.0%`, 95% CI `[-0.0%, 20.4%]`; stopped at `monte_carlo: 8, backtest: 7`) — unchanged from baseline.
- **`mined` (`n=9`):** `0/9` ROBUST (`0.0%`, 95% CI `[0.0%, 29.9%]`; stopped at `wfo: 6, monte_carlo: 3`) — unchanged from baseline.



