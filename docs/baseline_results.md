# Step 0.3 Baseline Results (`pre-audit-fixes` / `c757ab6` + Step 0.2/0.4)

Recorded after Step 0.2 (`pytest.ini`, `tests/conftest.py` order guards, 21 CLI scripts moved to `scripts/manual/`) and Step 0.4 (`tests/audit/test_batch1_{backtest,core}.py`).

Note: `git worktree` creation inside worker sandboxes fails with `Permission denied` on `.git/worktrees/`, so baseline checks were run directly in the workspace (baseline commit `c757ab6`, zero production edits applied yet).

---

## 1. Environment & Non-Pytest Baseline Checks

| Check | Command | Result |
|---|---|---|
| Bytecode compilation | `python -m compileall -q .` | Exit `0` (clean) |
| Pytest collection | `python -m pytest --collect-only -q --no-header -p no:cacheprovider` | `178 tests collected in 1.93s` (`157` in `tests/test_*.py` + `21` xfail in `tests/audit/`) |
| Runtime verification | `python tools/verify_runtime.py` | Exit `0` (MT5/ccxt/cryptography/sklearn/torch/xgboost installed; `kiteconnect` missing; 1 demo MT5 account in DB; 6 strategies in registry) |
| Server route dump | `python -c "import quant_server; print('url_map_rules:', len(quant_server.app.url_map._rules))"` | Exit `0` (`url_map_rules: 96`) |

---

## 2. Per-File Pytest Baseline (`tests/test_*.py`, one file at a time)

Command: `python -m pytest -q --no-header -p no:cacheprovider tests/<file>`

| File | Result | Wall Time | Notes |
|---|---|---:|---|
| `test_00_data_integrity.py` | `4 passed` | 3.24s | — |
| `test_01_backtest_validity.py` | `3 passed` | 3.65s | — |
| `test_02_to_08_strategy.py` | `7 passed` | 17.81s | — |
| `test_09_to_15_execution.py` | `7 passed` | 4.61s | — |
| `test_16_to_18_live.py` | `3 passed` | 3.22s | — |
| `test_account_risk_and_multistrategy.py` | **`2 failed, 4 passed`** | 110.92s | Both fail on `NameError: name 'os' is not defined` in `core/database_manager.py` (`test_account_daily_and_max_dd_persists_until_manual_reset`, `test_quant_server_upload_ast_edit_reset_council_clone_and_account_apis`) |
| `test_backtest_p1_correctness.py` | `4 passed` | 2.65s | — |
| `test_backtest_p2_agnostic_scaling.py` | `3 passed` | 2.62s | — |
| `test_backtest_p3_provenance_metrics.py` | `3 passed` | 2.42s | — |
| `test_backtest_p4_execution_parity.py` | `6 passed` | 2.84s | — |
| `test_backtest_p5_data_loader.py` | `3 passed` | 2.56s | — |
| `test_backtest_p6_validation_dsr_pbo.py` | `5 passed` | 220.06s | Timed out at 200s under concurrent CPU; passed standalone in `218.85s` |
| `test_backtest_p7_equity_portfolio.py` | `7 passed` | 47.93s | — |
| `test_backtest_p8_robustness_scorecard.py` | `2 passed` | 18.62s | — |
| `test_backtest_regression.py` | `2 passed` | 115.30s | Slow (`113.46s` pytest time) |
| `test_backtest_turtle_d1_fixes.py` | `3 passed` | 4.00s | — |
| `test_bias.py` | `4 passed` | 2.52s | — |
| `test_controls_optimizer_and_news.py` | `5 passed` | 3.48s | — |
| `test_end_to_end_runtime.py` | **`2 failed, 8 passed`** | 4.30s | `ModuleNotFoundError: No module named 'add_xm_account'` (`test_xm_helper_does_not_persist_failed_verification`, `test_xm_helper_persists_verified_balance_as_capital`) |
| `test_execution.py` | `4 passed` | 2.29s | — |
| `test_future_scope_studio_and_events.py` | **`1 failed, 11 passed`** | 106.73s | `test_news_trader_straddle_obeys_portfolio_risk_gate`: `Expected 'can_add_position' to have been called once. Called 0 times.` |
| `test_mt5_safety_and_routing.py` | `3 passed` | 2.52s | — |
| `test_p0_fixes.py` | `20 passed` | 17.30s | — |
| `test_portfolio_tca_and_council.py` | `6 passed` | 4.16s | — |
| `test_prop_eval_and_multistrategy.py` | `7 passed` | 217.82s | Timed out at 200s under concurrent CPU; passed standalone in `215.58s` |
| `test_quant_upgrades.py` | **`1 failed, 3 passed`** | 15.21s | `test_phase2_and_3_quant_strategies_causality_and_live_parity`: missing `backtesting/strategies_custom/vol_breakout_squeeze.py` |
| `test_safe_ai_gates.py` | `4 passed` | 3.87s | — |
| `test_strategy.py` | `5 passed` | 1.68s | — |
| `test_strategy_parity_and_sweep.py` | `5 passed` | 6.50s | — |

**Summary across 29 `tests/test_*.py` files:** `151 passed, 6 failed` (plus `21 xfailed` in `tests/audit/test_batch1_{backtest,core}.py` = `178` collected).

Baseline failures (4 files, 6 tests):
1. `test_account_risk_and_multistrategy.py` (2): `NameError: name 'os' is not defined` in `core/database_manager.py`.
2. `test_end_to_end_runtime.py` (2): `ModuleNotFoundError: No module named 'add_xm_account'`.
3. `test_future_scope_studio_and_events.py` (1): `test_news_trader_straddle_obeys_portfolio_risk_gate` (`can_add_position` not called).
4. `test_quant_upgrades.py` (1): `test_phase2_and_3_quant_strategies_causality_and_live_parity` (`vol_breakout_squeeze.py` missing).

---

## 3. Baseline Validation Calibration (`tools/validator_calibration.py`)

Output written to temporary scratch file and reported via `python tools/validator_calibration.py report`:

```text
scenario                   n  ROBUST   rate          95% CI   where the rest were stopped
edge drift=0.0002         15       0   0.0%   [-0.0%,20.4%]   {'sensitivity': 3, 'wfo': 3, 'backtest': 3, 'multiple_testing': 3, 'monte_carlo': 3}
edge drift=0.0005         15       0   0.0%   [-0.0%,20.4%]   {'sensitivity': 8, 'holdout': 6, 'multiple_testing': 1}
mined                      9       0   0.0%   [0.0%,29.9%]   {'wfo': 6, 'monte_carlo': 3}
noise                     15       0   0.0%   [-0.0%,20.4%]   {'monte_carlo': 8, 'backtest': 7}
```

- `noise`: `0/15` (`0.0%` false-pass rate; stopped at `monte_carlo`: 8, `backtest`: 7; `86.03s`).
- `mined`: `0/9` (`0.0%` false-pass rate within 90s budget; stopped at `wfo`: 6, `monte_carlo`: 3; `98.60s`).
- `edge drift=0.0002`: `0/15` (`0.0%`; stopped across `sensitivity`: 3, `wfo`: 3, `backtest`: 3, `multiple_testing`: 3, `monte_carlo`: 3; `82.90s`).
- `edge drift=0.0005`: `0/15` (`0.0%`; stopped at `sensitivity`: 8, `holdout`: 6, `multiple_testing`: 1; `50.13s`).
