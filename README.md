# CRAVE Trading Engine (v12.2)

Autonomous multi-market trading engine with an isolated, causal, cost-aware 5-phase backtest validation pipeline, Flask command-center dashboard, AI Council v2 review, and MT5 / multi-broker execution routing.

## Architecture Overview

```
d:\Desktop\engine
├── run_bot.py                   # CLI entry point (--paper | --live | --backtest | --readiness | --status | --setup)
├── quant_server.py              # Flask UI & JSON API server (127.0.0.1:8765, serves /dashboard)
├── crave_master.py              # Multi-profile bot/server launcher
├── strategy_adapters.py         # Legacy adapter wrappers (Hybrid, Structure, OrderFlow)
├── config/config.py             # Central configuration, MARKETS, KILL_ZONES, PARTIAL_BOOKING, ASSET_PARAMS
├── core/                        # TradingLoop, ExecutionAgent, PositionTracker, PaperTradingEngine, RiskAgent,
│                                # DatabaseManager, StrategyRegistry, BacktestEndpoints, ProcessSupervisor
├── backtesting/
│   ├── pipeline/                # Causal backtest engine (data -> backtest -> Monte Carlo -> WFO -> sensitivity/DSR/PBO)
│   ├── strategies_custom/       # Uploaded / custom Strategy subclasses (AST-validated via code_validator.py)
│   ├── backtest_agent.py        # Legacy indicator helper retained for LegacyAdapterStrategy
│   ├── mt5_replay_export.py     # Exports crave_replay.csv for MT5 CraveReplayEA
│   └── mt5_tester.py            # Launches MetaTrader 5 Strategy Tester
├── brokers/                     # BrokerRouter + MT5, Binance, Alpaca, Zerodha adapters
├── data/                        # MarketDataRouter + MT5 M1 cache (data/mt5_cache/)
├── engines/                     # Gold/Trend-PA, Hybrid, OrderFlow, VolBreakout, DailyBias, DynamicTP, Safeguard
├── intelligence/                # Council v2 debate engine, LLM router, Jarvis, news/orderflow sentinels
├── risk/ & wealth/              # PortfolioRiskEngine & ProfitAllocator
├── ml/                          # Regime classifier, feature engineering, LSTM/backtest scripts
├── options/                     # Options engine & Greeks monitor
├── dashboard/                   # Web UI (index.html, css/, js/) & Supabase pusher
├── interfaces/                  # Telegram & WebSocket managers
├── infra/ & security/           # AWS manager, state sync, watchdog, API sentinel, chaos monkey
└── tests/                       # Institutional & backtest test suites (test_00..test_18, test_backtest_p1..p7, regression)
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

# 3. Run bot in paper mode (safe default)
python run_bot.py --paper

# 4. Start dashboard & API server (http://127.0.0.1:8765/dashboard)
python quant_server.py

# 5. Run a causal backtest via CLI (single symbol or multi-asset portfolio basket)
python -m backtesting.pipeline.runner --run --strategy trend_pa_forex --symbol EURUSD=X --days 180 --friction-profile ecn
python -m backtesting.pipeline.runner --run --strategy trend_pa_forex --symbols EURUSD=X,XAUUSD=X --days 180 --friction-profile ecn

# 6. Run tests
python -m pytest tests/test_00_data_integrity.py tests/test_01_backtest_validity.py tests/test_02_to_08_strategy.py tests/test_09_to_15_execution.py tests/test_16_to_18_live.py -v
```

## Backtesting & Validation Pipeline (`backtesting/pipeline/`)

Every strategy submitted from the dashboard (`/api/backtests/run`) or CLI runs in a dedicated subprocess (`backtesting.pipeline.runner`):

1. **Phase 0 — Data & Causality**: Downloads real MT5 tick/M1 history (or loads CSV/Parquet), converts broker server time to UTC, checks trading-day coverage (`MIN_COVERAGE = 0.90`), and runs `causality_check()` to reject look-ahead bias.
2. **Phase 1 — Causal Simulation & Holdout Audit**: Enters on `open[j+1]`, uses real per-bar spread, ASK-side short triggers, exit-bar spread, rollover swaps, optional named friction profiles (`zero`, `ecn`, `conservative`), and isolates the final 30% OOS holdout slice (`holdout_evals` single-use taint audit). Supports multi-asset `PortfolioBacktest` when `symbols` has 2+ instruments.
3. **Phase 2 — Monte Carlo**: 5,000 IID + block bootstraps, 15% missed-fill drops, and 2x cost stress.
4. **Phase 3 — Walk-Forward Optimization (WFO)**: Rolling IS->OOS windows with `CLIP_IS_EXITS`, `PURGE_BARS=5`, and `EMBARGO_BARS=5`.
5. **Phase 4 — Sensitivity & Multiple-Testing Audit**: Parameter plateau vs. spike classification, 2D heatmap, regime survival, Deflated Sharpe Ratio (`DSR >= 0.95`), and purged CSCV Probability of Backtest Overfitting (`PBO <= 0.50`).

Live promotion (`live_ready=True` in `State/strategies.json`) remains gated behind human approval and `live_parity=True` enforcement (`/api/backtests/<job_id>/promote_symbol`).
