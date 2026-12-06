# Quant Architecture

**Verified against workspace source tree and executed backtest test suite (56 tests).**

## System Topology and Actual Data Flow

The runtime consists of separate processes coordinated via SQLite (`Database/`), JSON state (`State/`), and HTTP/SSE:

- `run_bot.py` defaults to paper mode unless `--live` or `TRADING_MODE=live` is specified.
- `crave_master.py` launches and supervises profile-isolated bot and server processes.
- `quant_server.py` runs the Flask API and serves the web dashboard at `/dashboard` (`dashboard/index.html`, `dashboard/css/`, `dashboard/js/`).
- `core/backtest_endpoints.py` manages backtest jobs and spawns `python -m backtesting.pipeline.runner --job-id <id>` in an isolated subprocess so MT5 `initialize()/shutdown()` calls and heavy CPU loops never block Flask or the live trading loop.

### Live / Paper Trading Flow (`core/trading_loop.py`)

`MarketDataRouter / DataAgent` $\to$ entry/session/news/regime gates $\to$ strategy dispatch (`OrderFlowAdapter`, `engines/gold_strategy.py`, or `backtesting.pipeline.strategies.resolve`) $\to$ `RiskAgent` & `risk/portfolio_risk_engine.py` $\to$ AI Council (`intelligence/council_v2/`) $\to$ `PaperTradingEngine` or `BrokerRouter` $\to$ `PositionTracker` (`State/crave_positions*.json` + `Database/` SQLite mirror).

### Backtest Pipeline Flow (`backtesting/pipeline/`)

1. **Strategy Resolution & Safety** (`strategies.py`, `code_validator.py`): Resolves seeded/registry strategies, custom uploaded Python strategies (AST-validated before saving), or legacy adapters.
2. **Data & Causality** (`mt5_downloader.py`, `data_store.py`): Fetches MT5 tick/M1 data into daily Parquet/CSV.GZ cache (`data/mt5_cache/`), or loads CSV/Parquet files (`load_ohlcv_file`) with MT5 point-to-price spread conversion, causal zero-spread fill, broker/UTC D1 rollover alignment, full-content dataset hashing (`compute_dataset_hash`), and `causality_check()`.
3. **Simulation Engine** (`engine.py`, `portfolio.py`, `settings.py`):
   - `BacktestContext`: Causal `open[j+1]` entry, conservative intrabar stop-before-target ambiguity resolution, ASK-side short stops/TPs, rollover swap charges, quote-to-account FX conversion (`quote_ccy_rate`) for lot sizing/margin/PnL, optional `max_vol_participation`, and named friction profiles (`zero`, `ecn`, `conservative`).
   - `PortfolioBacktest`: Multi-symbol shared-equity simulator enforcing `max_total_open`, `max_portfolio_heat_r`, vectorized rolling correlation limits (`max_corr`), and compounding margin caps; wired into `runner.py` and `/api/backtests/run` via `symbols`.
   - `detect_live_parity()`: Automatically flags runs using backtest-only features (`exit_signal`, `exit_stop_px`, `tp_dist`, `trail_atr_mult`, `order_type`, `size_mult`, `compounding`, `portfolio_simulation`, `aux_data`) so `/api/backtests/<job_id>/promote_symbol` refuses live promotion until live parity exists.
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
| **Core Runtime** | `core/trading_loop.py`, `core/execution_agent.py`, `core/position_tracker.py`, `core/paper_trading.py`, `core/risk_agent.py`, `core/strategy_registry.py`, `core/database_manager.py`, `core/prop_firm_guard.py`, `core/process_supervisor.py` | Execution loop, order routing, thread-safe position persistence, paper fills, risk checks, dynamic strategy registry (`State/strategies.json`) |
| **Backtest Pipeline** | `backtesting/pipeline/{runner,engine,phases,portfolio,data_store,mt5_downloader,strategies,code_validator,instrument_resolver,store,settings,notify}.py`, `core/backtest_endpoints.py` | Isolated 5-phase backtest engine, portfolio simulator, SQLite job/trial/holdout store, SSE progress stream |
| **Brokers & Data** | `brokers/{broker_router,broker_factory,mt5_agent,binance_agent,alpaca_stocks_agent,zerodha_agent}.py`, `data/market_data_router.py` | Broker adapters (`config/config.py` currently enables `forex`, `gold`, `crypto` via MT5; `us_stocks`, `india`, `options` disabled) |
| **Risk & Wealth** | `risk/portfolio_risk_engine.py`, `wealth/profit_allocator.py` | Portfolio heat/correlation risk controls and profit allocation |
| **Intelligence & ML** | `intelligence/council_v2/`, `intelligence/{agent_council,debate_engine,llm_router,news_sentinel,news_trader,strategy_evolver,trade_autopsy}.py`, `ml/{regime_classifier,feature_engineering,deep_regime_model,train_lstm,backtest_runner}.py` | Multi-agent strategy/signal debate, LLM routing, regime classification (`ml/models`) |
| **Dashboard & UI** | `dashboard/index.html`, `dashboard/{css,js}/`, `dashboard/supabase_pusher.py`, `core/account_endpoints_patch.py`, `core/supervisor_endpoints.py` | Local Flask dashboard (`/dashboard`), account/process management routes, optional Supabase sync |
| **Tests** | `tests/test_00_*`..`test_18_*`, `tests/test_backtest_p1_*`..`p7_*`, `tests/test_backtest_regression.py`, `tests/test_backtest_turtle_d1_fixes.py` | Data integrity, causality, strategy validation, execution/crash recovery, portfolio/parity, and bit-identical regression snapshots |

## Known Architectural Gaps to Keep in Mind

1. **Live vs. Backtest Dispatch Split**: `core/trading_loop.py` routes `trend_pa` through `engines/gold_strategy.py` while backtests run `TrendPAParam`, and custom `Strategy` execution in `TradingLoop` currently consumes `direction`, `conf`, and `grade` without honoring `exit_signal`, `exit_stop_px`, `tp_dist`, `trail_atr_mult`, or `order_type` (flagged via `live_parity=False` in the backtest engine).
2. **Legacy Coupling**: `LegacyAdapterStrategy` in `backtesting/pipeline/strategies.py` still wraps `strategy_adapters.py` and `backtesting/backtest_agent.py` in a Python bar-by-bar loop.
3. **Separate ML Runner**: `ml/backtest_runner.py` remains an offline ML training/walk-forward script writing to `data/trades.db` independently of `Database/backtest_runs.db`.
