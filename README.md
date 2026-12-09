# CRAVE Trading Engine (v12.2)

Autonomous multi-market trading engine with an isolated, causal, cost-aware 5-phase backtest validation pipeline, Flask command-center dashboard, AI Council v2 review, and MT5 / multi-broker execution routing.

## Architecture Overview

```
d:\Desktop\engine
├── run_bot.py                   # CLI entry point (--live | --backtest | --readiness | --status | --setup)
├── quant_server.py              # Flask UI & JSON API server (127.0.0.1:8765, /dashboard, /api/strategies/generate_code, /api/events/calendar, /api/tca/summary)
├── crave_master.py              # Multi-profile bot/server launcher
├── config/config.py             # Central configuration, MARKETS, KILL_ZONES, PARTIAL_BOOKING, ASSET_PARAMS
├── core/                        # TradingLoop (bar-close aligned + ranked batch allocation), RiskAgent,
│                                # PositionTracker, DatabaseManager (incl. TCA), StrategyRegistry,
│                                # StrategyHealth (auto-demotion), BacktestEndpoints, PropFirmGuard, ProcessSupervisor
├── backtesting/
│   ├── pipeline/                # Causal backtest engine (data -> backtest -> Monte Carlo -> WFO -> sensitivity/DSR/PBO)
│   ├── strategies_custom/       # Unified Strategy modules (uploaded + built-in quant strategies, AST-validated)
│   ├── mt5_replay_export.py     # Exports crave_replay.csv for MT5 CraveReplayEA
│   └── mt5_tester.py            # Launches MetaTrader 5 Strategy Tester
├── brokers/                     # BrokerRouter + MT5, Binance (open & close), Alpaca, Zerodha adapters
├── data/                        # MarketDataRouter + MT5 M1 cache (data/mt5_cache/)
├── engines/                     # DailyBias, DynamicTP, InstrumentScanner, EventHedgeManager, EconomicCalendar (SQLite + Surprise Z-score)
├── intelligence/                # Council v2, LLM router, StrategyConverter, EventClassifier, XScraper, NewsSentinel, NewsTrader (risk-gated)
├── risk/ & wealth/              # PortfolioRiskEngine (empirical rolling correlation + heat) & ProfitAllocator
├── ml/                          # Regime classifier, feature engineering, LSTM regime model, MetaLabeler (purged CV)
├── options/                     # Options engine & Greeks monitor
├── dashboard/                   # Web UI (index.html, css/, js/) & Supabase pusher
├── interfaces/                  # Telegram & WebSocket managers
├── infra/ & security/           # AWS manager, state sync, watchdog, API sentinel, chaos monkey
└── tests/                       # Institutional, parity, upgrade, and regression test suites
```

## Supported Markets (`config/config.py`)

| Market | Broker | Status | Notes |
|---|---|---|---|
| **Forex** | MT5 | Enabled | Majors/crosses (`EURUSD=X`, `GBPUSD=X`, `USDJPY=X`, etc.) |
| **Gold / Silver** | MT5 | Enabled | `XAUUSD=X`, `XAGUSD=X` |
| **Crypto** | MT5 CFD | Enabled | `BTCUSD`, `ETHUSD`, `SOLUSD` routed via MT5 |
| **US Stocks** | Alpaca | Disabled | Configured for `AAPL`, `NVDA`, `TSLA`, `MSFT`, `SPY`, `QQQ` |
| **India / Options** | Zerodha | Disabled | Disabled until active Kite credentials are configured |

## Quick Start

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Configure environment
cp .env.example .env

# 3. Run bot against connected MT5 Demo / Live broker
python run_bot.py

# 4. Start dashboard & API server (http://127.0.0.1:8765/dashboard)
python quant_server.py

# 5. Run a causal backtest via CLI (defaults to ECN friction profile)
python -m backtesting.pipeline.runner --run --strategy vol_breakout_squeeze --symbol EURUSD=X --days 180
python -m backtesting.pipeline.runner --run --strategy cross_asset_pairs --symbol XAUUSD=X --days 180
python -m backtesting.pipeline.runner --run --strategy fx_trend_vol_target --symbols EURUSD=X,XAUUSD=X --days 180

# 6. Run tests
python -m pytest tests/test_future_scope_studio_and_events.py tests/test_quant_upgrades.py tests/test_strategy_parity_and_sweep.py tests/test_account_risk_and_multistrategy.py tests/test_backtest_p1_correctness.py tests/test_backtest_p2_agnostic_scaling.py tests/test_backtest_p3_provenance_metrics.py tests/test_backtest_p4_execution_parity.py tests/test_backtest_p5_data_loader.py tests/test_backtest_p6_validation_dsr_pbo.py tests/test_backtest_p7_equity_portfolio.py tests/test_backtest_regression.py -v
```

## Backtesting & Validation Pipeline (`backtesting/pipeline/`)

Every strategy submitted from the dashboard (`/api/backtests/run`) or CLI runs in a dedicated subprocess (`backtesting.pipeline.runner`):

1. **Phase 0 — Data & Causality**: Downloads real MT5 tick/M1 history (or loads CSV/Parquet + any strategy-declared `AUX_SYMBOLS`), converts broker server time to UTC, checks trading-day coverage (`MIN_COVERAGE = 0.90`), and runs `causality_check()` to reject look-ahead bias.
2. **Phase 1 — Causal Simulation & Holdout Audit**: Enters on `open[j+1]`, uses real per-bar spread, ASK-side short triggers, exit-bar spread, rollover swaps, named friction profiles (`ecn` default, `zero`, `conservative`), and isolates the final 30% OOS holdout slice (`holdout_evals` single-use taint audit). Supports multi-asset `PortfolioBacktest` when `symbols` has 2+ instruments.
3. **Phase 2 — Monte Carlo**: 5,000 IID + block bootstraps, 15% missed-fill drops, and 2x cost stress.
4. **Phase 3 — Walk-Forward Optimization (WFO)**: Rolling IS->OOS windows with `CLIP_IS_EXITS`, `PURGE_BARS=5`, and `EMBARGO_BARS=5`.
5. **Phase 4 — Sensitivity & Multiple-Testing Audit**: Parameter plateau vs. spike classification, 2D heatmap, regime survival, Deflated Sharpe Ratio (`DSR >= 0.95`), and purged CSCV Probability of Backtest Overfitting (`PBO <= 0.50`).

Live promotion (`live_ready=True` in `State/strategies.json`) remains gated behind human approval and `live_parity=True` enforcement (`/api/backtests/<job_id>/promote_symbol`). Live strategies are also continuously monitored by `core/strategy_health.py` for rolling drawdown/expectancy drift.

## AI Strategy Studio & Unified Event Intelligence

- **Built-In AI Strategy Studio (`/api/strategies/generate_code` & `dashboard/index.html`)**: Converts Plain English, PineScript, or external Python scripts via `intelligence/strategy_converter.py` against [docs/STRATEGY_CONTRACT.md](docs/STRATEGY_CONTRACT.md) with a 3-layer verify-and-repair loop (AST safety gate + `causality_check()` + `detect_live_parity()`) and one-click `.py` download.
- **High-Impact Event Calendar & Multi-Source X/News Feed (`/api/events/calendar`)**: Ingests ForexFactory, TradingView, central-bank RSS (Fed/ECB/BOE/RBI/SEC/BLS), X API v2 / SocialData / RSSHub / Nitter, and GDELT/NewsAPI into `Database/crave.db` (`econ_events` table) via two-stage classification (`intelligence/event_classifier.py`) with Surprise Z-scores, blackout/volatility scaling in `TradingLoop`, risk-gated execution in `NewsTrader`, and offline point-in-time replay via `aux_data["econ_events"]` (`enforce_econ_blackout`).
