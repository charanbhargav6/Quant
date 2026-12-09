# CRAVE Quant — Future Scope

## 1. Built-In AI Strategy Studio & Automated Converter (Option 3) — IMPLEMENTED

**Goal:** Convert external trading scripts (PineScript, standalone Python backtesters such as `trap_all_in_one.py`, or plain-English specifications) into CRAVE-compatible `Strategy` classes directly inside the Dashboard — without external web servers or schema drift.

### Planned Design
1. **Dashboard Studio UI (Strategy Creator Modal Extension)**
   - Add an **"AI Convert / Generate"** button next to Python code mode in `dashboard/index.html`.
   - Accept raw source code (Python / PineScript) or natural-language rules + target timeframe/instrument.
   - Include a **Download `.py`** export button alongside **Save & Run Backtest** so generated strategies can also be saved locally.

2. **Backend Converter Endpoint (`POST /api/strategies/generate_code`)**
   - Dynamically inspects the live codebase at runtime rather than using static prompt copies:
     - Allowed & blocked AST symbols from `backtesting/pipeline/code_validator.py` (`ALLOWED_IMPORTS`, `BLOCKED_NAMES`).
     - `Strategy`, `Signals`, and `ParamSpec` dataclass signatures from `backtesting/pipeline/strategies.py`.
     - Execution rules and live parity contract from `backtesting/pipeline/engine.py` (`SimConfig`, `detect_live_parity`).
     - Causal pattern conventions (`as_unit("ns")`, confirmed-bar indexing) from `backtesting/pipeline/strategies_sweep.py`.
   - Calls the existing multi-provider LLM router (`intelligence/llm_router.py`).

3. **Automated Verify-and-Repair Loop (Before Returning Code)**
   - **Layer 1:** Run `validate_strategy_code(code)` (AST security check).
   - **Layer 2:** Instantiate the `Strategy` subclass and run `causality_check()` on synthetic/cached OHLCV data to catch look-ahead leakage (e.g., `.shift(-1)`, centered windows, or weekend HTF calendar arithmetic).
   - **Layer 3:** Run `detect_live_parity()` and verify `live_parity == True`.
   - If any check fails, automatically feed the exact validation/causality traceback back to the LLM (up to 2 repair passes) before returning verified code to the UI.

4. **Canonical Contract Document (`docs/STRATEGY_CONTRACT.md`)**
   - Maintain an offline human/LLM checklist documenting:
     - Exact class metadata (`TIMEFRAME`, `MARKET`, `INSTRUMENTS`, `RISK_PER_TRADE`, `MAX_POSITIONS`, `GATE_POLICY`, `EXECUTION_RULES`, `PARTIAL_STAGES`).
     - Timestamp precision (`pd.DatetimeIndex(...).as_unit("ns")`) for Pandas 2/3/4 safety.
     - Causal HTF pivot confirmation (`avail = ht_ns[i + L] + step_ns`).
     - Live parity requirements for `TradingLoop` execution.

## 2. High-Impact Event Calendar & Multi-Source News / X (Twitter) Intelligence — IMPLEMENTED

**Goal:** Build a reliable, production-grade high-impact event calendar and real-time breaking-news detector pulling from X/Twitter, economic calendars, central banks, and financial newswires — feeding unified blackout gates, event-volatility regimes, and risk-checked event strategies (plus historical event timestamps for backtest parity).

### Why Upgrade Existing Prototypes
- Currently, calendar/news logic is fragmented across `engines/economic_calendar.py` (TradingView + hardcoded 2025–2026 FOMC/RBI dates), `intelligence/news_sentinel.py` (ForexFactory JSON + RSS + NewsAPI/GDELT/GNews with keyword sentiment), `intelligence/x_scraper.py` (public Nitter RSS rotation, which is frequently rate-limited/dead, + naive keyword matching), and `intelligence/news_trader.py` (executes directly via `mt5_agent` bypassing `TradingLoop` / `PortfolioRiskEngine` / `PositionTracker`).
- Backtests (`backtesting/pipeline/engine.py`) currently have no historical economic-calendar or news-blackout feed (`aux_data`), creating live-vs-backtest divergence around FOMC/CPI/NFP windows.

### Planned Design
1. **Reliable Multi-Source Ingestion Layer**
   - **Scheduled Economic Calendar:** Primary + fallback structured feeds (ForexFactory / Investing / TradingView / official central bank ICS/JSON schedules for Fed, ECB, BOE, BOJ, RBI) with Surprise Z-Score tracking (`(Actual - Consensus) / Historical StdDev`), revision tracking, and automatic currency/asset impact mapping.
   - **X (Twitter) & Social Stream:** Official X API v2 filtered stream (or resilient paid aggregator/relay such as SocialData/Apify/official wire accounts) tracking verified market-moving handles (Fed officials, Treasury, policymakers, macro desks, breaking news wires like `@DeItaone`, `@FirstSquawk`, `@WatcherGuru`) with sub-minute polling/streaming and deduplication.
   - **Institutional Wire & Official RSS:** SEC/Fed/ECB/BOE/RBI press releases, BLS/BEA release endpoints, exchange status feeds, and GDELT/NewsAPI/Finnhub/Polygon news webhooks.

2. **High-Impact Classification & Surprise Scoring (NLP + LLM Router)**
   - Replace static keyword matching with a two-stage classifier:
     - **Stage 1 (Fast Rule/Embedding Filter):** Deduplicate breaking items across X + wires, score source credibility, extract ticker/currency entities (`USD`, `XAU`, `BTC`, `EUR`, `US_EQUITIES`, `IN_EQUITIES`), and detect high-impact event categories (`rate_decision`, `inflation_print`, `labor_report`, `tariff_geopolitics`, `exchange_outage`, `earnings`).
     - **Stage 2 (LLM/FinBERT Semantic Classifier via `intelligence/llm_router.py`):** Classify `impact_tier` (`critical` / `high` / `medium` / `low`), `directional_bias` + confidence, `horizon` (`spike_minutes` vs `macro_shift`), and generate a structured event card.

3. **Unified Event Calendar Store & Dashboard Integration**
   - Persist scheduled + unscheduled (breaking X/news) events into SQLite (`Database/crave.db` or a dedicated calendar table) with exact UTC timestamps (`published_utc`, `ingested_utc`, `event_utc`) to preserve point-in-time causality.
   - Expose `/api/events/calendar` and a live **Event Calendar & Breaking Impact Feed** panel in `dashboard/index.html` showing countdowns, consensus vs actual, X breaking alerts, and active blackout/hedge states.

4. **Risk-Gated Execution & Backtest Parity**
   - Route all calendar blackouts, volatility size-scaling, and post-news/event trades through `core/trading_loop.py`, `core/risk_agent.py`, and `risk/portfolio_risk_engine.py` (eliminating direct untracked order placement in `news_trader.py`).
   - Export historical point-in-time event windows into `backtesting/pipeline/data_store.py` (`aux_data["econ_events"]`) so strategies and `BacktestContext` can simulate the exact same pre/post-news blackout and volatility rules offline.
