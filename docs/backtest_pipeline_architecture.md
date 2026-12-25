# CRAVE Backtest Pipeline — Architecture

This document describes the architecture, process model, execution phases, persistence layer, and validation gates of the CRAVE backtesting pipeline.

---

## 1. System & Process Architecture

The Flask server never runs heavy simulations in-process. Jobs are queued in SQLite and executed by a detached Python worker (`backtesting.pipeline.runner`) that streams progress via JSON snapshots and append-only event logs.

```mermaid
flowchart TB
    subgraph Clients["Clients & Entrypoints"]
        UI1["Backtest Tab UI (dashboard/js/pages/backtest-page.js)"]
        UI2["Robustness Desk (dashboard/robustness_desk.html)"]
        CLI["CLI (python -m backtesting.pipeline.runner)"]
    end

    subgraph Server["Flask Server & Job Manager (quant_server.py + core/backtest_endpoints.py)"]
        API["REST & SSE Routes (/api/backtests/*)"]
        Guard["Origin Guard (_guard)"]
        Mgr["JobManager (2s poll tick -> claim_job -> Popen)"]
        API --> Guard
        API --> Mgr
    end

    subgraph Storage["Persistence & IPC (backtesting/pipeline/store.py)"]
        DB[("Database/backtest_runs.db\n(jobs, trials, holdout_evals)")]
        RunDir["State/backtests/<job_id>/\n(snapshot.json, events.jsonl, trades.json,\nprovenance.json, heartbeat, CANCEL)"]
    end

    subgraph StrategyLayer["Strategy Resolution & Safety"]
        Reg["Strategy Registry\n(core/strategy_registry.py, State/strategies.json)"]
        Strat["backtesting/pipeline/strategies.py\n(resolve, Strategy, Signals, ParamSpec, causality_check)"]
        Cust["Custom Strategies\n(backtesting/strategies_custom/*.py)"]
        AST["backtesting/pipeline/code_validator.py\n(Layer 1 AST + Layer 2 AI Council)"]
        Cust --> AST
        Reg --> Strat
        Cust --> Strat
    end

    subgraph Runner["Detached Runner Process (backtesting/pipeline/runner.py)"]
        Data["mt5_downloader.py + data_store.py\n(MT5 cache, resampling, dataset hash)"]
        Eng["engine.py + gates.py\n(BacktestContext, MTF/Bias/KZ gates, summarize, MTM)"]
        Port["portfolio.py\n(PortfolioBacktest: multi-symbol)"]
        Phases["phases.py\n(MC, WFO, Sensitivity, DSR/PBO,\nPrice-Path Null, Scorecard)"]
        Rep["report.py\n(Firm Report: JSON, HTML, CSV, MD, Workbench)"]
        Out["notify.py + mt5_replay_export.py + mt5_tester.py\n(Telegram, AI Council, crave_replay.csv, MT5)"]
    end

    UI1 -->|POST / GET / SSE| API
    UI2 -->|GET /export?format=workbench| API
    CLI -->|direct run_job| Runner
    API -->|read snapshot / events / DB| Storage
    Mgr -->|spawns subprocess| Runner
    Runner -->|JobState + SQLite writes| Storage
    Runner --> StrategyLayer
    Runner --> Data
    Runner --> Eng
    Runner --> Port
    Runner --> Phases
    API --> Rep
    Rep -->|reads| Storage
    Runner --> Out
```

---

## 2. Execution & Validation Flow (`runner.py`)

`run_job(jid)` branches between multi-asset portfolio simulation (`len(symbols) >= 2`) and the full single-asset 5-phase validation pipeline with holdout isolation.

```mermaid
flowchart TD
    Start(["run_job(jid)"]) --> Multi{"len(symbols) >= 2?"}

    Multi -->|Yes| PF["_run_portfolio_job\n(PortfolioBacktest -> MC -> primary-symbol WFO & Sens)"]
    PF --> PFEnd(["Verdict: ROBUST / FAILED_* / INCONCLUSIVE\n(no holdout audit or scorecard)"])

    Multi -->|No| P0["Phase 0: Data & Causality\n(mt5_downloader + data_store + friction profile)"]
    P0 --> P0Gate{"Coverage OK,\ncontract_size valid,\ncausality_check OK?"}
    P0Gate -->|No| P0Fail(["Abort: NO_DATA / MISSING_CONTRACT_SIZE /\nLOOKAHEAD_DETECTED -> AI Council"])

    P0Gate -->|Yes| Split["IS / Holdout Split\n(is_pct=70% -> _is_ctx; rest held in _holdout_bars)"]
    Split --> P1["Phase 1: IS Backtest\n(_is_ctx.run -> summarize -> provenance.json, trades.json)"]
    P1 --> Side["Side Effects: record full trial,\nexport crave_replay.csv, optional MT5 trigger,\nIS vs Holdout audit (record_holdout_eval)"]
    Side --> P1Gate{"Trades >= MIN_TRADES\nand net edge > 0?"}

    P1Gate -->|"< MIN_TRADES"| IncLow(["Finish: INCONCLUSIVE_LOW_SAMPLE"])
    P1Gate -->|"<= 0 edge"| Neg(["Finish: NEGATIVE -> _negative_flow -> AI Council"])

    P1Gate -->|Pass| P2["Phase 2: Monte Carlo (run_monte_carlo)\nIID + Block bootstrap, 15% drop, 2x cost,\nPermutation test, Cost curve, Sizing compare"]
    P2 --> P3["Phase 3: Walk-Forward (run_wfo)\nRolling IS optimize (log via _wfo_trial_cb)\n-> OOS test with purge & embargo"]
    P3 --> P4["Phase 4: Sensitivity & Rigor\nrun_sensitivity + heatmap +\nrun_multiple_testing_audit (DSR & CSCV PBO) +\nrun_price_path_mc + compute_robustness_scorecard"]

    P4 --> Holdout["Holdout Gate\n(not tainted, trades >= 20, exp > 0, PF > 1)"]
    Holdout --> Verdict(["Final Verdict: ROBUST / FAILED_* / INCONCLUSIVE\nUpdate DB + snapshot.json + Telegram\n(optional AI Council if COUNCIL_ON_PHASE_FAILURE)"])
```

---

## 3. Core Modules

| Layer | Module | Responsibilities |
|---|---|---|
| **API & Job Daemon** | `core/backtest_endpoints.py` | Flask endpoints (`/api/backtests/run`, `/stream`, `/export`, `/cancel`, `/delete`, `/promote_symbol`, `/mt5_trigger`), Origin check (`_guard`), `JobManager` polling every 2s |
| **Orchestrator** | `backtesting/pipeline/runner.py` | Single-asset (`run_job`) & multi-asset (`_run_portfolio_job`) execution, friction profile resolution, IS/OOS holdout split & audit, provenance, AI Council handoff |
| **Configuration** | `backtesting/pipeline/settings.py` | `BT_*` env overrides, friction profiles (`zero`, `ecn`, `conservative`), timeframe scaling, phase thresholds (`MIN_TRADES`, `MC`, `WFO`, `SENS`, `DSR_MIN`, `PBO_MAX`, `HOLDOUT_*`) |
| **Persistence & IPC** | `backtesting/pipeline/store.py` | SQLite access (`jobs`, `trials`, `holdout_evals`), `JobState` atomic `snapshot.json` updates, `events.jsonl` stream, `heartbeat`, `CANCEL` flag |
| **Data & Cache** | `backtesting/pipeline/data_store.py` | Daily M1 Parquet/CSV.gz cache, timeframe resampling, coverage/quality checks, deterministic `compute_dataset_hash` |
| **MT5 Downloader** | `backtesting/pipeline/mt5_downloader.py` | Downloads tick/M1 history from MT5 into `data/mt5_cache/` |
| **Strategy Contract** | `backtesting/pipeline/strategies.py` | `ParamSpec`, `Signals`, `Strategy`, `resolve()`, `list_backtestable()`, look-ahead `causality_check()` |
| **Code Safety Gate** | `backtesting/pipeline/code_validator.py` | Layer 1 AST allow/block-list for uploaded strategies + Layer 2 AI Council safety review |
| **Execution Simulator** | `backtesting/pipeline/engine.py` | `BacktestContext` causal bar-by-bar simulator (SL evaluated before TP, spread/slippage/swap, trailing/partial exits), `summarize()`, `_compute_mtm_stats()` |
| **Execution Gates** | `backtesting/pipeline/gates.py` | Causal HTF swing structure (`get_struct_dir`) & UTC kill-zone filter (`in_kill_zone`) |
| **Portfolio Sim** | `backtesting/pipeline/portfolio.py` | `PortfolioBacktest` across multiple `BacktestContext` symbols (open count, heat, correlation, shared equity) |
| **Validation Phases** | `backtesting/pipeline/phases.py` | `run_monte_carlo`, `run_wfo`, `run_sensitivity`, `run_sensitivity_heatmap`, `run_multiple_testing_audit` (DSR + CSCV PBO), `run_price_path_mc`, `compute_robustness_scorecard` |
| **Reporting** | `backtesting/pipeline/report.py` | `build_firm_report()` + exporters for JSON, HTML tear sheet, CSV trades, Markdown, and Robustness Desk workbench JSON |
| **Notifications & Replay** | `backtesting/pipeline/notify.py` | Telegram notifications + AI Council review & child candidate creation (`_child_candidate` in `runner.py`) |

---

## 4. Storage Layout

- **`Database/backtest_runs.db` (SQLite, WAL mode)**
  - `jobs`: Job metadata, status, verdict, per-phase status, summary JSON, params, provenance JSON.
  - `trials`: Cumulative trial registry keyed by `lineage_id` (populated by Phase 1 full runs and `_wfo_trial_cb`) used by DSR.
  - `holdout_evals`: Tracks how many times a `(lineage_id, holdout_hash)` slice has been evaluated (`HOLDOUT_MAX_EVALS = 1`).
- **`State/backtests/<job_id>/`**
  - `snapshot.json`: Atomic live state snapshot read by polling clients and SSE fallback.
  - `events.jsonl`: Append-only event log (`phase_start`, `phase_progress`, `phase_done`, `live`, `log`, `finished`).
  - `trades.json` & `provenance.json`: Full trade ledger and reproducibility hashes (`code_hash`, `data_hash`, `settings_hash`).
  - `heartbeat` & `CANCEL`: Liveness timestamp and cooperative cancellation flag.

---

## 5. Robustness Scorecard & Verdict Logic

### Phase Statuses & Verdict
In single-asset runs, the final verdict aggregates `monte_carlo`, `wfo`, `sensitivity`, `multiple_testing` (if `FAIL`), and `holdout` (when `holdout_isolate=True`):
- **`ROBUST`**: All evaluated components passed.
- **`FAILED_<COMPONENTS>`**: One or more components returned `FAIL` (e.g. `FAILED_WFO+MULTIPLE_TESTING`).
- **`INCONCLUSIVE`**: No component failed, but at least one lacked sufficient sample/windows (`INCONCLUSIVE`).

### Robustness Scorecard (`compute_robustness_scorecard`)
Scores `0–100` (`A >= 80`, `B >= 65`, `C >= 50`, `D < 50`) using weighted components (normalized to 100% if `Beats Price-Path Null Worlds` is skipped):

| Component | Default Weight | Primary Inputs |
|---|---:|---|
| Walk-Forward Efficiency & Folds | 15% | `wfe / 0.8` (60%) + profitable OOS window share (40%) |
| WFO Parameter Stability | 10% | `_wfo_param_stability` across folds |
| Sensitivity Plateau & Joint Nudge | 15% | `PLATEAU` parameter share (50%) + joint nudge profitable share (50%) |
| Sign-Flip Permutation Edge | 15% | `run_permutation_test` p-value |
| Deflated Sharpe & CSCV PBO | 15% | `dsr` (60%) + `1 - pbo` (40%) |
| Monte Carlo Block Tail Safety | 10% | Block MC `dd_p95` (60%) + `p_ruin` (40%) |
| Cost Stress Capacity (`3x = full`) | 10% | `breakeven_cost_multiple` from `run_cost_stress_curve` |
| Beats Price-Path Null Worlds | 10% | `real_percentile` vs block-resampled synthetic paths (omitted when skipped) |
