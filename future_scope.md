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

---

## 3. Institutional Backtest Report Overhaul & Multi-Strategy Analytics — PLANNED

**Goal:** Transform the unified Backtest tab (`dashboard/js/pages/backtest-page.js` + `backtesting/pipeline/runner.py`, `phases.py`, `report.py`) from an overwhelming set of dense validation summaries into a clear, actionable research workstation modeled on the best practices observed in the 14-tab `swing-target-nq` report screenshots—while preserving CRAVE's strict anti-overfitting and frozen-holdout guarantees.

> **Consolidation completed first:** Interactive Monte Carlo What-If controls (`Sims`, `Risk %`, `Prop DD Limit`, `Fan Mode`, 120-path spaghetti overlay, diagnostic preview on skipped runs) and the WFO IS/OOS timeline bar are now built directly into `dashboard/js/pages/backtest-page.js`, and the separate `dashboard/robustness_desk.html` / `/robustness-desk` page has been removed.

### Planned Phased Upgrades (Adapted From Reference Screenshots)

1. **Phase 3A — 3-Tier Verdict Clarity & Plain-English Measures (`Overview` & `Measures`)**
   - Organize validation rules into three explicit visual buckets so traders immediately know what failed vs. what is advisory:
     - **`STOPS` (Hard Gates):** Look-ahead check, real friction costs modeled, net expectancy > 0, frozen holdout pass.
     - **`Threshold Warnings (Does Not Stop)`:** Trade count depth, top-10 trade profit concentration (`≤ 25%`), profitable years share, neighbor fragility, low-N warnings.
     - **`Information / Research Context`:** Deflated Sharpe (DSR), CSCV PBO, Price-Path Null rank, Hansen SPA / t-stat.
   - Add a **Measures Table** switching cleanly between `All | Longs | Shorts` and **`Before Costs | After 1x Costs | After 2x Costs`**, paired with a 1-line plain-English **`Explanation`** column next to every metric (`SQN`, `Expectancy R`, `Profit Factor`, `Cost at PF = 1`, `WFE`, `DSR`, `PBO`).
   - Show Search (In-Sample) vs. Frozen Holdout metrics **side-by-side** (summary-only on Holdout).

2. **Phase 3B — Cost-Comparison Equity, Underwater Drawdowns & Heatmaps (`Result & Equity`)**
   - Render overlaid **`Before Costs | After Costs | After 2x Costs`** equity curves (`engine.py` / `report.py` already record gross `rg`, cost `c`, and net `r` per trade).
   - Add an **Underwater Equity Drawdown** chart showing how long capital remains below peak, plus a **Top-10 Largest Drawdowns** table (`Peak Date`, `Bottom Date`, `Recovery Date`, `Depth ($ and %)`, `Days to Bottom`, `Recovery Days`, `Total Underwater Days`).
   - Add a **Month × Year Net Profit Heatmap** (`Jan–Dec` columns × `Year` rows) and **Annual Results Breakdown** table (`Before / After / After 2x` profit, PF, Sharpe, trades) directly inside the UI tab (expanding `yearly_breakdown` already computed in `engine.py` / `report.py`).
   - Add **Rolling 63-day / 126-day Sharpe Ratio** and **Rolling Annualized Volatility** charts to expose regime decay (e.g., an edge that worked in one year and flatlined afterward).

3. **Phase 3C — Actionable Trade Diagnostics & Time Splits (`Trades` & `MAE/MFE` — Strictly In-Sample)**
   - **Per-Trade Ledger Tab:** Sortable/filterable table reading `report.equity_curve` (Entry/Exit timestamps, side, prices, SL, lots, Gross R, Cost R, Net R, PnL $, MAE R, MFE R, Bars held, Exit outcome).
   - **Distribution & Execution Quality Charts:** Trade PnL histogram with mean marker, Result vs. Hold Duration scatter (`time in trade` vs outcome), **MAE vs. MFE scatter** (how far price went against vs. with the trade), Profit Capture Ratio (`result / MFE`), and **Exit Reasons** breakdown (`exit_outcomes`: TP vs. SL vs. Trailing vs. Timeout).
   - **Time-of-Day / Day-of-Week / Month Breakdown:** Average net trade + PF + win rate by Entry Hour (exchange/NY timezone), Day of Week, and Calendar Month with **95% confidence error bars** and automatic **muted greying whenever `n < 30` trades** plus a warning banner that mining filters from this tab adds a new search trial.
   - **Strict Anti-Leakage Guardrail (Improvement over Reference Screenshots):** Never render trade-level `Time`, `MAE/MFE`, or `Distribution` slicing on **Frozen Holdout** data; keep those diagnostic views restricted to **In-Sample / Non-Holdout** bars so the sealed holdout cannot be subtly peeked and tuned against.

4. **Phase 3D — Full Multi-Strategy Portfolio Parity (`_run_portfolio_job`)**
   - Upgrade `_run_portfolio_job()` in `backtesting/pipeline/runner.py` so multi-strategy portfolio jobs stop returning `PORTFOLIO_PARTIAL`:
     - Compute portfolio-wide **Institutional Scorecard**, **Cost Stress Sweep**, **DSR / PBO**, and **Consolidated Equity / Annual / Monthly Heatmaps / Top-10 Drawdowns**.
     - Aggregate **WFO** and **Sensitivity** checks across all portfolio legs (or a synchronized portfolio WFO pass) rather than only evaluating `primary_leg`.
     - Retain CRAVE's stronger **Block Bootstrap + Skip+Noise** simulation (enhanced visually with sample spaghetti curves and prop-firm DD limit lines) over order-only shuffling, and keep the calibrated **`PBO ≤ 0.50`** gate rather than overly sensitive `≤ 0.05` cutoffs on correlated parameter grids.
