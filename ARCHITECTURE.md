# Quant Architecture

**Verified against workspace source tree and executed backtest/upgrade test suite.**

## System Topology and Actual Data Flow

The runtime consists of separate processes coordinated via SQLite (`Database/`), JSON state (`State/`), and HTTP/SSE:

- `run_bot.py` runs against connected MT5 Demo / Live / Prop Firm or exchange accounts (`TRADING_MODE = "live"` in `config/config.py`; virtual paper-trading ledger has been removed).
- `crave_master.py` launches and supervises profile-isolated bot and server processes.
- `quant_server.py` runs the Flask API (including `/api/tca/summary` and `/api/backtests/*`) and serves the web dashboard at `/dashboard` (`dashboard/index.html`, `dashboard/css/`, `dashboard/js/`).
- `core/backtest_endpoints.py` manages backtest jobs and spawns `python -m backtesting.pipeline.runner --job-id <id>` in an isolated subprocess so MT5 `initialize()/shutdown()` calls and heavy CPU loops never block Flask or the live trading loop.

### Live Trading Flow (`core/trading_loop.py`)

Bar-close aligned wakeup (`_next_wakeup_delay`) $\to$ exit & MT5 deal reconciliation (`_process_exit_signals`, `_reconcile_mt5_closed`) + hourly live strategy health/auto-demotion check (`core/strategy_health.py`) $\to$ `MarketDataRouter / DataAgent` $\to$ calendar/prop-firm/regime gates (`_regime_checked_collect`) $\to$ strategy dispatch (`backtesting.pipeline.strategies.resolve` + causal `AUX_SYMBOLS` context alignment via `_generate_strategy_signals`) $\to$ empirical rolling correlation sizing & limits (`risk/portfolio_risk_engine.py`) + `RiskAgent` $\to$ global ranked batch scoring (`_prepare_trade_candidate` sorted by `rank_score`) $\to$ optional AI Council (`intelligence/agent_council.py`) $\to$ `BrokerRouter` (`mt5`, `binance`, `alpaca`, `zerodha`) $\to$ `PositionTracker` (`State/crave_positions*.json` + `Database/` SQLite mirror) + realized slippage/latency TCA logging (`tca_records` table).

### Backtest Pipeline Flow (`backtesting/pipeline/`)

1. **Strategy Resolution & Safety** (`strategies.py`, `strategies_custom/`, `strategies_sweep.py`, `code_validator.py`): Resolves all strategies (`custom:<id>` stored in `backtesting/strategies_custom/` + `State/strategies.json`, including `vol_breakout_squeeze`, `cross_asset_pairs`, `fx_trend_vol_target`, and user uploads) through one unified AST-validated registry path.
2. **Data & Causality** (`mt5_downloader.py`, `data_store.py`, `runner.py`): Fetches MT5 tick/M1 data into daily Parquet/CSV.GZ cache (`data/mt5_cache/`), loads CSV/Parquet files (`load_ohlcv_file`) plus any declared `AUX_SYMBOLS`, with MT5 point-to-price spread conversion, causal zero-spread fill, broker/UTC D1 rollover alignment, full-content dataset hashing (`compute_dataset_hash`), and `causality_check()`.
3. **Simulation Engine** (`engine.py`, `portfolio.py`, `settings.py`):
   - `BacktestContext`: Causal `open[j+1]` entry, conservative intrabar stop-before-target ambiguity resolution, ASK-side short stops/TPs, rollover swap charges, quote-to-account FX conversion (`quote_ccy_rate`) for lot sizing/margin/PnL, optional `max_vol_participation`, and named friction profiles (`ecn` default, `zero`, `conservative`).
   - `PortfolioBacktest`: Multi-symbol shared-equity simulator enforcing `max_total_open`, `max_portfolio_heat_r`, vectorized rolling correlation limits (`max_corr`), and compounding margin caps; wired into `runner.py` and `/api/backtests/run` via `symbols`.
   - `detect_live_parity()`: Automatically flags runs using backtest-only features (`reverse_on_signal`, `sizing_mode:compounding`, `portfolio_simulation`, or undeclared/non-live `multi_asset_context`) so `/api/backtests/<job_id>/promote_symbol` refuses live promotion until live parity exists. Strategy fields `risk_dist`, `tp_dist`, `exit_signal`, `exit_stop_px`, `trail_atr_mult`, `max_hold_bars`, `eod_flatten`, `limit/stop orders`, `size_mult`, and live-resolvable `AUX_SYMBOLS` have full live parity.
4. **Validation Phases** (`phases.py`, `store.py`, `runner.py`):
   - Single-use holdout isolation (`holdout_evals` table in `Database/backtest_runs.db`).
   - Monte Carlo (`run_monte_carlo`): 5,000 IID & block bootstraps, missed fills, 2x cost stress.
   - Walk-Forward Optimization (`run_wfo`): Rolling IS/OOS with `CLIP_IS_EXITS`, `PURGE_BARS`, `EMBARGO_BARS`, and per-window memoization.
   - Sensitivity & Multiple Testing (`run_sensitivity`, `run_sensitivity_heatmap`, `run_multiple_testing_audit`): Plateau/spike classification, 2D parameter grid, Deflated Sharpe Ratio (`compute_deflated_sharpe`) over deduplicated cumulative `trials`, and purged CSCV PBO (`compute_pbo_cscv`) using bar-by-bar MTM returns.
   - MT5 Replay Export (`mt5_replay_export.py`, `mt5_tester.py`): Writes `crave_replay.csv` and optionally launches MT5 Strategy Tester.

## Component Inventory

| Area | Key Files | Purpose |
|---|---|---|
| **Entry Points** | `run_bot.py`, `quant_server.py`, `crave_master.py` | Bot CLI, Flask UI/API (`:8765`), multi-profile process launcher |
| **Core Runtime** | `core/trading_loop.py`, `core/position_tracker.py`, `core/risk_agent.py`, `core/strategy_registry.py`, `core/strategy_health.py`, `core/database_manager.py`, `core/prop_firm_guard.py`, `core/process_supervisor.py` | Bar-close execution loop, ranked batch allocation, thread-safe position persistence, risk & health auto-demotion, TCA telemetry, dynamic strategy registry (`State/strategies.json`) |
| **Backtest Pipeline & Strategy Library** | `backtesting/pipeline/{runner,engine,phases,portfolio,data_store,mt5_downloader,strategies,strategies_sweep,code_validator,instrument_resolver,store,settings,notify}.py`, `backtesting/strategies_custom/{vol_breakout_squeeze,cross_asset_pairs,fx_trend_vol_target}.py`, `core/backtest_endpoints.py` | Isolated 5-phase backtest engine, unified custom/quant strategy library, portfolio simulator, SQLite job/trial/holdout store, SSE progress stream |
| **Brokers & Data** | `brokers/{broker_router,broker_factory,mt5_agent,binance_agent,alpaca_stocks_agent,zerodha_agent}.py`, `data/market_data_router.py` | Broker adapters (`config/config.py` currently enables `forex`, `gold`, `crypto` via MT5; `us_stocks`, `india`, `options` disabled) |
| **Risk & Wealth** | `risk/portfolio_risk_engine.py`, `wealth/profit_allocator.py` | Empirical rolling correlation scaling/blocks, portfolio heat controls, profit allocation |
| **Intelligence & ML** | `intelligence/council_v2/`, `intelligence/{agent_council,llm_router,news_sentinel,news_trader,strategy_evolver,trade_autopsy}.py`, `ml/{regime_classifier,feature_engineering,deep_regime_model,meta_labeler,backtest_runner}.py` | Multi-agent strategy/signal debate, LLM routing, risk-gated news trading, regime classification, purged-CV meta-labeling (`ml/models`) |
| **Dashboard & UI** | `dashboard/index.html`, `dashboard/{css,js}/`, `dashboard/supabase_pusher.py`, `core/account_endpoints_patch.py`, `core/supervisor_endpoints.py` | Local Flask dashboard (`/dashboard`), account/process management routes, optional Supabase sync |
| **Tests** | `tests/test_quant_upgrades.py`, `tests/test_strategy_parity_and_sweep.py`, `tests/test_account_risk_and_multistrategy.py`, `tests/test_backtest_p1_*`..`p7_*`, `tests/test_backtest_regression.py` | Data integrity, causality, strategy validation, upgrade verification, live parity, and bit-identical regression snapshots |

## Known Architectural Gaps to Keep in Mind

1. **Portfolio Simulation Live Parity**: `PortfolioBacktest` (`sizing_mode="compounding"` / multi-symbol basket jobs) remains `backtest_only` in `runner.py` until multi-symbol portfolio promotion is supported in `strategy_registry.py`.
2. **News & Social Event Pipeline**: `engines/economic_calendar.py`, `intelligence/x_scraper.py`, and `intelligence/news_sentinel.py` remain early prototypes pending the full Event Calendar & X/Twitter upgrade specified in `future_scope.md`.
3. **Separate ML Runner**: `ml/backtest_runner.py` remains an offline ML training/walk-forward script writing to `data/trades.db` independently of `Database/backtest_runs.db`.
