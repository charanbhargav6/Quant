# Execution plan: audit fixes, in order, each checked twice

Source: `audit_findings_and_cleanup_plan.md` (sections A1–A6, batches 1–4). Order = the audit's batch order.
Where I deviate from the audit it is marked **⚑ DEVIATION** with the reason. Items marked **[VERIFIED]** I reproduced myself on
branch `p0-validity-fixes` (head `c757ab6`); everything else is **[AUDIT CLAIM]**: write the failing test first and if the probe
does not fail, STOP and report instead of "fixing" it.

## 0. How the agent must work (read before touching code)

### 0.1 The two-check rule (applies to EVERY fix)
| Step | What | Passes when |
|---|---|---|
| 1. Probe → failing test | Turn the audit's probe into a pytest test in `tests/audit/` (use `@pytest.mark.xfail(strict=True)` until fixed) | Test fails on the unfixed code for the stated reason |
| 2. Fix | Smallest change; same line endings (many files are CRLF); touch no unrelated lines | Diff is local, no gate/threshold loosened |
| **3. Check A (author)** | Remove `xfail`; run the new test + the whole file(s) that cover that module, one file at a time with `timeout` | New test passes, no previously-passing test fails |
| **4. Check B (independent)** | Do ALL of: (a) **revert test**: `git stash` only the fix → the new test must FAIL again; (b) **fresh worktree**: `git worktree add /tmp/chk HEAD` and rerun Check A there; (c) a **different review pass/agent** reads the diff with the checklist in 0.3; (d) the **fix-specific second check** named in the tables below (replay, differential, calibration, probe re-run, runtime smoke) | All four agree |
| 5. Commit | One commit per fix: `area: what (audit A#-row)`; message lists Check A and Check B results | Both checks green |

If Check A passes but Check B (a) does not fail when reverted, the test is worthless: rewrite it.

### 0.2 Commands (run in the foreground; background jobs get killed)
```
pytest -q --no-header -p no:cacheprovider tests/<file>.py            # one file at a time, wrap in: timeout 280
git worktree add /tmp/base <baseline-tag>                            # baseline comparison tree
ruff check --select F821,F811 .                                      # undefined names repo-wide (catches missing imports / unbound closures)
python -m compileall -q .                                            # syntax everywhere
python tools/validator_calibration.py run --scenario noise|mined|edge ...   # validation power/false-pass (batches touching backtesting/pipeline)
python tools/verify_runtime.py                                       # existing runtime check
```
Known slow tests: `test_backtest_p6…full_runner_pipeline…` (~75 s alone), `test_backtest_regression` (~45–80 s). Known baseline failure
(not ours): `test_backtest_p5_data_loader.py::test_zero_spread_causal_fill_across_timeframes_and_resampling`. Needs `flask-cors` installed.

### 0.3 Review checklist for Check B (c)
- Does the diff loosen, remove or reorder any gate/threshold/verdict rule? (not allowed)
- Any holdout metric printed/logged/forwarded outside the holdout stage, or to the council? (not allowed)
- Any unrelated file touched, formatting sweep, line-ending change, `State/` or secrets staged? (not allowed)
- Does a test exist that fails without the fix? Was it seen failing? Are edge cases (empty, None, 0, CRLF, tz) covered?
- Live-trading code: is there a dry-run/paper path to verify without real orders? Never test with real money.

### 0.4 Gates between batches (all must pass before the next batch starts)
1. Full suite per file vs baseline: only the documented baseline failures remain; list any new failure.
2. `ruff F821/F811` clean on the files touched; `compileall` clean.
3. If `backtesting/pipeline/**` changed: calibration harness before vs after: false-pass stays 0/N on noise and mined; edge power not reduced beyond
   its confidence interval; record the numbers in `docs/validation_calibration.md`.
4. End-to-end `run_job` on one single-symbol and one portfolio job (small date range) completes through all phases.
5. `quant_server` imports and route map dumps without error (`python -c "import quant_server; print(len(quant_server.app.url_map._rules))"`).
6. For live-trading batches (2): 24–48 h paper-trading dry run with the kill switch tested, before any real account is re-enabled.

## STEP 0: before Batch 1 (same day) ⚑ DEVIATION: not in the audit
| # | Task | Check A | Check B |
|---|---|---|---|
| 0.1 | **Live-safety stop.** Confirm whether live accounts are running. If yes: pause the live loop or enable the kill switch until Batch 2.1–2.4 are done | n/a | A human confirms in the broker UI that no strategy is placing orders |
| 0.2 | **Neutralise `tests/test_trade.py` and the other import-time scripts** (audit A6: 20 CLI scripts; `test_trade.py` warns it places a live MT5 order). Move to `scripts/manual/`; add `pytest.ini` (`testpaths = tests`); add a `conftest.py` guard that raises if any order function (`order_send`, `submit_order`, `place_order`) is called during tests | `pytest --collect-only -q` shows 0 collection errors and does not import MT5 order code | `git grep -nE "order_send\|submit_order\|place_order" tests/` has no module-level calls; run collection with `MetaTrader5.order_send` monkeypatched to raise |
| 0.3 | **Tag the baseline**: `git tag pre-audit-fixes`; record per-file test results in `docs/baseline_results.md` | — | A fresh worktree of the tag reproduces the recorded results |
| 0.4 | **Probe→test scaffolding**: create `tests/audit/` with one xfail(strict) test per audit probe listed below | Every test xfails | Reviewer confirms each test's failure reason matches the audit row |
| 0.5 | **Secrets scan** of working tree AND history (`gitleaks detect`); rotate anything found; confirm `.env` and `State/` runtime files are ignored | Scan clean | Second tool (`trufflehog`) agrees |

## BATCH 1: P0 foundations & security (audit §5 Batch 1)
Order within the batch: crashes first (cheap, certain), then guards, then sandbox, then store.

| # | Audit ref | Fix | Check A (test) | Check B (second check) |
|---|---|---|---|---|
| 1.1 | A3 `database_manager.py:331,333,414,443` **[VERIFIED]** | Add `import os` | Call `_mirror_cloud()` with env unset → no `NameError`; `update_account_risk_limits` doesn't crash | `ruff check --select F821 .` repo-wide: fix every hit (this also finds other missing imports) |
| 1.2 | A5 `debate_engine.py:204-240` **[VERIFIED]** | Define/guard `_emit` for `quick_market_assessment` | `/api/council/assess` with mocked LLM returns 200 | `ruff F821` clean; manual call of the endpoint |
| 1.3 | A4 CSRF/Origin guard (`quant_server.py` 8 routes + `account_endpoints_patch.py` + `supervisor_endpoints.py`) | ONE `@app.before_request` Origin + token guard for POST/PUT/DELETE/PATCH on `/api/*`; fail-closed token on `/unlock_live` and `/emergency_stop` | **Enumerate `app.url_map`**: every mutating rule rejects a missing Origin/token (so future routes can't be missed) | `curl` the 3 critical endpoints: no token → 403, wrong Origin → 403, valid → 200; diff the `url_map` dump before/after |
| 1.4 | A4 Zerodha OAuth (`account_endpoints_patch.py:55,69,318-455`) | Validate `profile` with `^[A-Za-z0-9_-]{1,40}$`; HTML-escape `{message}`; state/CSRF token; lock the pending slot | `profile="../x"` → 400; `<script>` in message is escaped; two threads don't clobber `_pending_zerodha` | `git grep -n "{message}"` in HTML builders returns only escaped uses |
| 1.5 | A4 `/api/positions`, supabase-config GET, `DELETE /api/accounts/<id>` | `get_all()` instead of `.items()`; make the GET idempotent + locked; pass `db` to `get_supervisor`; `<account_id>` converter accepts string logins | Positions returns rows; DELETE returns 200/404 not 500; GET config twice starts one thread | Route smoke via Flask test client for each |
| 1.6 | A1 `code_validator.py` / `strategy_lint.py` **[VERIFIED bypass: 4/4 payloads accepted]** | (a) Block dunder attribute access, `__builtins__`, `getattr/globals/locals/vars/eval/exec/compile/__import__`; validate `ImportFrom` **names** against an allowlist; check class base; lint negative `np.roll(-k)` and non-constant `shift(k)`; **do NOT ban `np.roll(x, +1)`** (audit §1.2) | The 4 audit payloads rejected; **every existing `strategies_custom/*.py` still validates OK** (no false rejects) | Fuzz list of ≥30 known Python sandbox escapes all rejected |
| 1.6b | ⚑ DEVIATION | **A denylist cannot be made secure.** Run generated strategy code in an isolated subprocess: no network, restricted filesystem, CPU/memory/time limits, no access to broker env vars. Until then treat generated strategies as untrusted | Inside the sandbox: opening a socket, reading `.env`, and `os.system` all fail | Run a deliberately malicious strategy file; confirm the server process and secrets are untouched |
| 1.7 | A2 `store.py` | Lock `_schema_ready` (keep it a `set`, audit §4); `update_job(jid)` with empty kwargs no-op; `JobState` continues `seq` from `events.jsonl` | 8 threads call `conn()` once → schema created once; empty update doesn't raise; seq monotonic after reopen | The 7 existing tests that depend on `_schema_ready` still pass |
| 1.8 | A2 `get_lineage_trials(limit=500)` **[VERIFIED]** (DSR trial count depends on it) | Return DISTINCT `(code_hash, params_hash)` aggregates (keep best-trades row), not the last 500 rows | Insert ≥ 800 rows over 4 lineages' worth of WFO windows: count of distinct keys returned equals an independent SQL `COUNT(DISTINCT …)` | DSR `registry_trials` on a real multi-job lineage equals that SQL count |
| 1.9 | ⚑ my bug, `strategies.py` `causality_check` **[VERIFIED crash]** | Skip non-DataFrame `aux_data` values (e.g. `econ_events` list) in poison + truncation paths; add `htf` and `symbol` to the context exactly as `engine.py:369` | `aux_data={"econ_events":[{…}]}` no longer raises; htf strategy gets the same context as the engine | Run `causality_check` on every registered strategy (registry-wide test) |

**Batch 1 gate:** 0.4 gates 1,2,5. No route accepts a cross-origin mutating request.

## BATCH 2: P0 financial & live safety (audit §5 Batch 2)
⚑ DEVIATION: if real accounts are live, do 2.1–2.4 *before* Batch 1's non-urgent items; they lose money directly. Paper-test everything; no real orders.

| # | Audit ref | Fix | Check A | Check B |
|---|---|---|---|---|
| 2.1 | A3 breakeven freeze (`dynamic_tp_engine.py`, `portfolio_risk_engine.py`, `alpaca_stocks_agent.py`) **[VERIFIED pattern in dynamic_tp_engine.py]** | `PositionTracker.risk_distance(pos)` = `original_sl → stop_loss → current_sl`; use it in all 4 modules (incl. NewsTrader) | After SL→breakeven, 2R/3R/4R partials and trailing still fire; no division by zero | Replay one recorded position lifecycle through old vs new code and diff the actions; `git grep "abs(.*current_sl"` has no hits |
| 2.2 | A3 `PortfolioRiskEngine._emergency_close_position` | `BrokerRouter.close_position(..., partial_qty=...)` that is **never** blocked by the walk-forward strategy gate | Close with an empty strategy name succeeds on the paper broker | **Kill-switch drill** on a paper account: flatten all positions, measure time |
| 2.3 | A3 `RiskAgent.size_position` vs `TradingLoop` | Pass `risk_pct` explicitly; gate `_compound` behind `USE_COMPOUNDING`; no mutation of `self.max_risk_per_trade` across threads | Loop risk 0.5% → size equals 0.5%, not 2% | Property test over random equity/SL: risk$ ≤ configured cap |
| 2.4 | A3 equity fallback + `PropFirmGuard` | `_get_current_equity()` order: MT5 → Alpaca → Binance → Zerodha → `ACCOUNT_SIZE`; no silent `10000.0`; guard persists and delegates DD enforcement to `DatabaseManager.check_and_update_account_dd()` (keep the short-key alias map, audit §4) | `PropFirmGuard('ftmo',100000)` fed 100000 → no breach; fed a real 10% drawdown → breach | Run the guard over a recorded equity curve; compare with the DB check |
| 2.5 | A3 `_log_signal` / `ml/feature_engineering.py` | Don't turn `Liquidity_Sweep` into a bool then `.get()` it; EMA via `ewm` not `rolling().mean()` | `extract_features` works with the real context; EMA50/200 match pandas `ewm` | Run on 20 recorded signal contexts: no exceptions, features saved |
| 2.6 | A5 `news_trader.py` | Stop squaring risk; check `get_portfolio_risk()` before the `_get_mode()=="off"` return (fixes `test_news_trader_straddle_obeys_portfolio_risk_gate`); route orders through `MT5Agent`; register straddles in `PositionTracker` | `1.5% × 1.5%` bug gone; the failing test passes | Paper straddle appears in the tracker and DB |
| 2.7 | A1 swap sign **[VERIFIED: negative swap value raised mean R 0.8496→0.8570]** | Keep `settings.py` signed (<0 cost, >0 credit) and `engine.py` positive-as-cost; **negate at the adapter boundary** in `runner.py` and `prop_validator.py` (also for user `opts` overrides) | Using a `conservative` profile lowers R by about `swap × days held` | Analytic check: mean-R delta = swap_r × mean days held ±tolerance; calibration harness before/after; **update baselines deliberately and list them in the commit** |
| 2.8 | A2 `prop_validator.py` | `step_count` not calendar ordinals; weekend check by actual weekend crossing, not "> 48 h"; overlapping intraday DD; `AUX_SYMBOLS`; holdout peek handling | Toy sequences with known pass/fail outcomes (15-day sample, `min_days=20` → not "0% timeout 20/20") | Brute-force simulator on tiny inputs agrees with the validator |
| 2.9 | A3/A5 runtime crashers: `telegram_interface`, `node_orchestrator`, `run_bot`, `trade_recap`, `profit_allocator`, `binance_agent` (`calculate_lot_size`, `modify_sl`, `get_closed_trades`, symbol mapping, `reduceOnly`+`closePosition`) | Fix imports/singletons/signatures; keep `BinanceAgent.calculate_lot_size` 4-arg compatible (add optional `entry`, `sl`) | Import each module and call each handler with mocks | `ruff F821`; Binance **testnet** order round-trip; `tools/verify_runtime.py` |
| 2.10 | A3 P1 items (partial_close signature in `jarvis_manager`, Greeks, `streak_state` reset, `process_supervisor` timers, `secrets_vault` key cache, Alpaca `alpaca-py`) | One commit per file | Unit test per item (e.g. ITM put expiry delta = −1) | Compare Greeks with a reference Black-Scholes implementation |

**Batch 2 gate:** gates 1,2,5 + 24–48 h paper dry run; kill switch drill passed; a human signs off before live accounts are re-enabled.

## BATCH 3: P1 parity, validation, dashboard (audit §5 Batch 3)
| # | Audit ref | Fix | Check A | Check B |
|---|---|---|---|---|
| 3.1 | A1 `engine.py` fast-path drops custom execution fields; MTM/`_quote_to_acct`; `cost_mult`; `summarize` | Wire `has_custom_execution_fields` into `need_general`; add `_quote_to_acct` in MTM; keep `summarize` additive under `sizing_mode="additive_r"` (audit §4) | USDJPY −0.5R dip no longer reports 375% DD; strategies with `tp_dist/exit_signal/...` take the general path | **Differential test**: random strategies through fast and general paths must give identical trades when the extra fields are off |
| 3.2 | A2 `phases.py` | `skip_noise` denominator (verify first: audit says it divides by `n`; I only saw `cnt` used in the iid-drop line); CSCV PBO mid-rank/ties **[VERIFIED: ties → 0.0]**; WFO embargo scaling in `run_wfo` only (settings stays 5); respect `risk_per_trade`; `S.SENS["STEPS"]`; `<10`-trade neighbours as dead; heatmap uses `sp.step`; price-path with `econ_events`-only aux | One test per item; PBO of identical columns ≈ 0.5, not 0.0 | **Calibration harness before/after**: noise & mined false-pass stay 0; edge power recorded; any change explained |
| 3.3 | A2 `portfolio.py` | Exit-bar overlap with `max_total_open`; no `fillna(0.0)` bias in correlations; non-USD base conversion | Toy trades `e=10..11` and `e=11..12` with `max_total_open=1` → second rejected | Cross-check one portfolio against the sum of single-leg runs |
| 3.4 | A1 `holdout.py`, `data_store.py`, `mt5_replay_export.py`, `mt5_tester.py` | If the lineage already used its look, an under-min-trades run returns tainted/FAIL (keep no-spend only while looks remain); `plan_split` requires most of the frozen holdout present; spread units/`dataset_hash` dtype stable; MT5 export uses `t["size"]` | Lineage used once, rerun with 5 trades → tainted; existing `test_p0_fixes` holdout tests pass | Re-run the integration jobs: holdout frozen once, reused, evaluated once |
| 3.5 | A1 prefix-invariance (`custom_4c5a65eb`, `custom_98f3d539`, `strategies_sweep`) | Guard `n < N_MIN` must not exceed `start`; applies on 1h/4h | `causality_check` passes on 1h for all strategies | **Registry-wide test** on 15m, 1h, 4h for every `live_ready=True` strategy |
| 3.6 | A2 `report.py` + `robustness_desk.html` | Fix `wfe` key; add `row_labels/col_labels/pbo` and update the desk **in the same commit** | Report shows WFE and PBO | Open the desk with a real `results.json`; no console errors |
| 3.7 | A6 dashboard | Shared `escHtml`; `window.ConnMgr` casing (no duplicate EventSource); `data-service` default `'api'`; `mt5_terminal_path`/`confirm_live`; `%` vs `$` units; XSS sinks | Node test: `escHtml('<img onerror=…>')` is inert in every sink | Browser smoke (Playwright): load each page, assert 0 console errors and 1 EventSource |
| 3.8 | ⚑ not in the audit (from my review) | (a) `_legs_individually_validated` must match code_hash + params + timeframe + holdout key, not just `(strategy_ref, symbol)`; (b) **preflight**: tell the user the days needed for WFO at the chosen timeframe (the 180-day default can never pass WFO at ≥1h); (c) heavier-mining DSR test with a diverse strategy family | (a) a stale ROBUST job on other params no longer promotes a portfolio; (b) 180 days at 1h reports "need ≥ N days"; (c) harness shows false-pass rate with K≥150 mined | Calibration harness numbers committed |

**Batch 3 gate:** all gates, with the calibration table in the PR description.

## BATCH 4: P2 cleanup, tests, deduplication (audit §5 Batch 4)
Do this last. Never delete in the same PR that fixes behaviour.
| # | Task | Check A | Check B |
|---|---|---|---|
| 4.1 | Replace the 13 empty `pass` stubs with real tests or delete; fix swallowed assertion in `test_09_to_15_execution.py:92-95`; fix `add_xm_account` and `vol_breakout_squeeze` tests; BOM in `test_crypto.py` | `pytest tests/` green apart from the documented baseline | Mutation sanity: break one function on purpose, a test fails |
| 4.2 | **Archive before delete.** Move zero-caller files to `_archive/` (`ml/backtest_runner.py`, `security/*` per your decision, obsolete `tools/*`, `Setup/*.sh`). Delete only after one release with no breakage | `git grep` shows zero references; full suite passes | Import graph tool (`pydeps`/`vulture`) shows the module unreachable |
| 4.3 | Files with callers (`backtest_agent.py`, 4 retired custom strategies, `execution_agent.py`, `strategy_agent.py`, `terminal_ui.py`, `mock-provider.js`): update callers and `State/strategies.json` **in the same commit** | Callers' tests pass | `git grep` of the old path returns nothing outside `_archive/` |
| 4.4 | Rename `account_endpoints_patch.py` → `account_endpoints.py` with a one-release shim re-export (8 importers) | All 8 importers work | Old import path still works and warns |
| 4.5 | Unify duplicated helpers one at a time (`_wilder_atr`, SYMBOL_MAP, `_quote_to_acct`, daily Sharpe, `escHtml`, …); standardise singletons on `get_ws()/get_aws()` | Behaviour-preserving: golden outputs identical | Differential test old vs new helper on random inputs |

## Your decisions (my recommendations)
1. `security/{api_sentinel,chaos_monkey}.py`: archive. `jarvis_manager.py`: keep behind its feature flag, fix with tests, do not wire to live positions until paper-tested.
2. `ALLOW_REVERSAL`: keep `backtest_only` (`deployable=False`) until live reversal is implemented and tested.
3. Retired custom strategies: move to `_archive/`, update `strategy_workspace/` and `State/strategies.json`, delete later.

## Final sign-off (after Batch 4)
- Full suite vs baseline, calibration table, end-to-end single + portfolio jobs, 48 h paper run, secrets scan clean, `ruff F821` clean repo-wide.
- Report to the owner: per fix → Check A result, Check B result, commit hash; list of anything unverified.
