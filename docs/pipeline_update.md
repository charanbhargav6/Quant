# CRAVE Backtest Pipeline — Update Plan
**Filename:** `pipeline_update.md`  
**Purpose:** Document the current architecture, identify what should be verified or improved, and define a safe, staged implementation plan.

> **Scope and evidence note:** The current-state inventory below is based on the supplied CRAVE architecture document/diagram and preliminary source observations. A component shown in the architecture is not automatically proven correct or fully operational. Items labelled **Verify** require source-level inspection and tests before being classified as defects. This plan does not authorize immediate code changes.

---

## 1. Executive summary

CRAVE is already designed as a multi-stage quantitative research and backtesting platform. It includes:

- Flask API endpoints and a detached worker process.
- SQLite job/trial/holdout registries and per-job state/event files.
- Market-data downloading, caching, resampling, and dataset hashing.
- Strategy registration, custom-strategy validation, and causality checks.
- A chronological simulation engine with transaction-friction modelling.
- Multi-symbol portfolio simulation.
- Monte Carlo, walk-forward optimization (WFO), sensitivity analysis, DSR/PBO, price-path null tests, and a weighted robustness scorecard.
- Reports, exports, Telegram alerts, AI Council review, and optional MT5 replay/tester integration.

**Recommendation:** do not rebuild the pipeline or add more statistical features first. Audit the correctness and interaction of existing components, repair high-risk issues, and only then expand functionality.

The target outcome is a reproducible pipeline where every verdict can be traced to versioned data, strategy code, configuration, trade-level results, validation results, and explicit decision rules.

## 2. Current architecture — inventory

| Layer | Current component(s) described in the architecture | What it is intended to do | Initial action |
|---|---|---|---|
| User interface | Backtest Tab UI; Robustness Desk; CLI runner | Submit jobs, show progress/results, export reports, run jobs from CLI | Verify UI/API contract and CLI parity |
| API and job control | `quant_server.py`; `core/backtest_endpoints.py`; `JobManager` | REST/SSE routes, origin guard, job claiming, subprocess launch | Verify authentication/authorization, duplicate requests, cancellation, process cleanup |
| Persistence and IPC | `backtesting/pipeline/store.py`; SQLite WAL; snapshots/events/heartbeat/CANCEL | Store jobs, trials, holdout evaluations, progress, and cancellation state | Verify atomicity, concurrency, migrations, and recovery after crashes |
| Data | `mt5_downloader.py`; `data_store.py`; MT5 cache | Download, cache, resample, validate coverage, hash datasets | Verify timestamp/timezone handling, duplicates, gaps, stale cache, symbol metadata |
| Strategy layer | `core/strategy_registry.py`; `strategies.py`; custom strategies; `code_validator.py` | Resolve strategies/parameters/signals and validate uploaded code | Verify reproducibility, interface consistency, and sandbox boundaries |
| Execution engine | `engine.py`; `gates.py` | Simulate trades bar by bar, account for friction and exits, compute MTM/equity metrics | Highest-priority mathematical and causal audit |
| Portfolio engine | `portfolio.py` | Simulate multiple symbols with shared equity, exposure/heat/correlation controls | Verify synchronized chronology, capital allocation, cross-asset risk, and portfolio accounting |
| Validation phases | `phases.py` | Monte Carlo, WFO, sensitivity, DSR/PBO, price-path null tests, scorecard | Independently verify formulas, sampling, fold construction, and trial coverage |
| Reporting | `report.py` | Produce JSON, HTML, CSV, Markdown, and workbench exports | Verify all report metrics match stored results |
| Notifications/replay | `notify.py`; MT5 replay/export/tester modules | Telegram, AI Council review, replay CSV, optional MT5 testing | Ensure downstream actions cannot bypass gates or alter frozen candidates |

### Existing execution flow described by the architecture

1. A UI or CLI submits a backtest job.
2. The API/job manager queues the job and starts a detached runner.
3. The runner resolves the strategy, data, and friction profile.
4. A multi-symbol request takes the portfolio branch; a single-symbol request enters the staged validation path.
5. The single-symbol path checks data/causality, separates in-sample data from holdout, runs the in-sample backtest, then runs validation phases and the holdout gate.
6. The runner persists snapshots, events, trades, provenance, phase results, and a final verdict.
7. Reports, notifications, and optional replay/testing outputs are generated.

---

## 3. Target architecture

The aim is to retain the existing modular design while tightening boundaries between simulation, experiment selection, independent validation, and verdict construction.

```mermaid
flowchart TB
    UI["Backtest UI / Robustness Desk / CLI"]
    API["Flask API + Origin/Auth Guard"]
    JM["Job Manager / Queue / Cancellation"]
    RUN["Detached Runner / Orchestrator"]

    REG["Strategy Registry + Versioned Strategy Contract"]
    DATA["Data Service\nCache • Quality • Metadata • Dataset Hash"]
    CAUSAL["Causality & Time Integrity Gate"]
    SIM["Deterministic Execution Engine"]
    PORT["Portfolio Coordinator"]
    LEDGER["Canonical Trade Ledger + Equity/Exposure Ledger"]

    EXP["Experiment Registry\nAll trials • Parameters • Lineage • Selection history"]
    WFO["WFO / Purge / Embargo"]
    ROB["Robustness Tests\nMC • Sensitivity • Costs • DSR/PBO • Null tests"]
    HOLD["Isolated Holdout Service\nFrozen candidate • Atomic evaluation limit"]
    HARD["Hard-Gate Validator"]
    SCORE["Versioned Scorecard"]
    VERDICT["Verdict Engine"]
    DB[("SQLite / Results Store")]
    ART["Per-run Artifacts\nSnapshot • Events • Trades • Provenance"]
    REPORT["Report Builder / Dashboard / Alerts"]

    UI --> API --> JM --> RUN
    RUN --> REG
    RUN --> DATA --> CAUSAL
    REG --> CAUSAL
    CAUSAL --> SIM
    CAUSAL --> PORT
    SIM --> LEDGER
    PORT --> LEDGER
    LEDGER --> EXP
    EXP --> WFO --> ROB
    EXP --> HOLD
    ROB --> HARD
    HOLD --> HARD
    LEDGER --> HARD
    HARD --> SCORE --> VERDICT
    RUN <--> DB
    RUN <--> ART
    EXP <--> DB
    HOLD <--> DB
    VERDICT --> DB
    VERDICT --> REPORT
    DB --> REPORT
    ART --> REPORT
    REPORT --> UI
```

### Design rules

1. **One canonical accounting path:** all single-asset and portfolio results must use documented ledger/accounting contracts.
2. **Causal data access:** strategies cannot read future bars or unfinished higher-timeframe bars.
3. **Immutable experiment evidence:** every evaluated parameter set, including failed or discarded trials, is recorded.
4. **Frozen candidate before holdout:** the holdout must not participate in parameter selection, candidate revision, or repeated trial-and-error.
5. **Hard gates before scores:** fatal integrity failures cannot be offset by a high weighted score.
6. **Versioned verdicts:** the final result records the exact rule/threshold version used.
7. **Reproducible reports:** every displayed number is traceable to stored run outputs and metric definitions.
8. **Safe process lifecycle:** a job can be cancelled, recovered, or marked failed without leaving ambiguous state.

---

## 4. Priority improvements

### P0 — Audit first; do not modify code yet

**Goal:** establish what exists and what actually works.

Inspect the real implementations and call graph for:

- `backtesting/pipeline/runner.py`
- `backtesting/pipeline/engine.py`
- `backtesting/pipeline/phases.py`
- `backtesting/pipeline/store.py`
- `backtesting/pipeline/data_store.py`
- `backtesting/pipeline/strategies.py`
- `backtesting/pipeline/portfolio.py`
- `backtesting/pipeline/settings.py`
- `backtesting/pipeline/report.py`
- `core/backtest_endpoints.py`
- Relevant tests and custom-strategy validation code.

For each feature, record one status:
- **EXISTS_AND_VERIFIED**
- **EXISTS_BUT_BROKEN**
- **PARTIALLY_IMPLEMENTED**
- **MISSING**
- **UNKNOWN / NOT TESTED**

**Deliverable:** source-backed audit table with file/function, observed behavior, test evidence, risk, and proposed fix.

### P1 — Execution correctness and causal integrity

Audit and test:

- Signal time versus order/fill time; prevent trading on information from a completed bar before it was available.
- Higher-timeframe and multi-timeframe feature alignment.
- Stop-loss/take-profit collisions within the same OHLC bar.
- Spread side, slippage, commission, swap/financing, contract size, tick value, quantity rounding, and currency conversion where applicable.
- Trailing stops and partial exits, including realized/unrealized P&L transitions.
- Equity curve, mark-to-market, drawdown, exposure, and margin calculations.
- Timezones, daylight-saving transitions, market sessions, missing bars, duplicate bars, and resampling boundaries.

**Required tests:** tiny hand-calculated fixtures for long and short trades, costs, same-bar exit ambiguity, partial exits, gaps, no-trade cases, and multi-timeframe timing.

**Acceptance:** independent expected values match the engine; all assumptions are explicit; causality tests fail on deliberately introduced leakage.

### P2 — Holdout isolation and experiment lineage

The architecture describes an IS/holdout split and a holdout evaluation registry. Verify:

- The candidate configuration is frozen before holdout access.
- Holdout bars are not exposed to strategy optimization or WFO selection.
- Evaluation limits are atomic and enforced across concurrent jobs.
- Re-running under a new lineage cannot silently reuse the same holdout for repeated selection.
- AI Council recommendations, child candidates, retries, and manual promotions cannot use holdout feedback to tune the same candidate.
- Every trial—including failed, rejected, and manually selected candidates—is recorded.
- Data, code, settings, costs, and metric-definition hashes are persisted.

**Acceptance:** automated tests prove that repeated/concurrent holdout evaluations are blocked and that the selected candidate's configuration cannot change after holdout evaluation starts.

### P3 — Unify single-symbol and portfolio validation

The documented flow has separate single-symbol and multi-symbol branches. The portfolio branch does not currently describe the same holdout audit/scorecard sequence as the single-symbol branch.

Improve this by defining a shared validation contract, while retaining portfolio-specific calculations:

- Portfolio-level untouched holdout.
- Combined portfolio equity and drawdown.
- Cross-symbol chronology and asynchronous/missing-bar handling.
- Shared capital, concurrent positions, leverage/margin, exposure, and correlation risk.
- Portfolio-level costs and position sizing.
- Portfolio-specific WFO and sensitivity checks where appropriate.

**Acceptance:** the report clearly states which checks ran, which did not apply, and which are unavailable. `ROBUST` must not mean materially different things without an explicit validation class.

### P4 — Verify statistical rigor

Do not assume that a phase name proves a statistically correct implementation. Independently test:

- Monte Carlo IID versus block-bootstrap assumptions and block lengths.
- Trade dropping, cost stress, permutation tests, and sizing comparisons.
- WFO fold boundaries, train/test separation, purge/embargo, and parameter selection.
- Sensitivity plateaus and joint parameter nudges.
- Deflated Sharpe Ratio (DSR) inputs, return-frequency consistency, and number of trials.
- CSCV/PBO partitioning and handling of missing/invalid trials.
- Price-path null construction and comparison statistic.
- Scorecard normalization when a component is skipped.
- Minimum sample requirements and treatment of insufficient data.

**Acceptance:** formula-level unit tests, deterministic seeded tests where applicable, documented assumptions, and known-answer fixtures. Statistical tests should return `INCONCLUSIVE` when assumptions or sample size are insufficient.

### P5 — Hard-gate verdict engine

Separate **integrity gates** from **performance/robustness scoring**.

Suggested integrity gates:
- Data invalid or insufficient.
- Contract/instrument metadata missing or inconsistent.
- Look-ahead or causality failure.
- Accounting invariant failure.
- Candidate/holdout contamination.
- Missing critical phase result or corrupted provenance.

Suggested research gates (thresholds must be configurable and justified):
- Minimum trade count and validation-window coverage.
- Positive net expectancy after the declared cost scenario.
- WFO out-of-sample criteria.
- Robustness and statistical criteria.
- Holdout criteria, if enabled and eligible.

A weighted score should summarize quality only after hard gates pass. It should never convert a fatal integrity failure into a passing verdict.

### P6 — Reproducibility, observability, and reporting

- Store a run manifest with code version/hash, dataset hash, strategy version, parameters, settings, friction profile, seed, and metric-definition version.
- Make every phase emit explicit `started`, `completed`, `failed`, or `inconclusive` state and a reason.
- Verify worker crashes, stale heartbeats, cancellation, and restart/recovery behavior.
- Compare UI, JSON, CSV, HTML, and SQLite outputs for metric consistency.
- Make report generation read the persisted result contract rather than recomputing metrics with a different formula.
- Keep a clear distinction between a failed phase, a skipped phase, and a phase that was not applicable.

### P7 — AI Council and downstream actions

AI review should be an analysis assistant, not an authority that can override integrity gates.

- Pass the Council a versioned evidence bundle: trades, metrics, assumptions, failures, and provenance.
- Require recommendations to identify evidence and uncertainty.
- Store proposed child candidates as new trials with parent lineage.
- Re-run all applicable gates for every child candidate.
- Do not automatically promote a candidate to live/MT5 execution solely because the Council recommends it.
- Treat code validation as defense in depth; AST checks and AI review are not a substitute for sandboxing and process/resource limits.

---

## 5. Execution roadmap and acceptance criteria

| Phase | Work | Exit criteria |
|---|---|---|
| 0. Read-only audit | Map modules, entry points, call graph, and tests | Every critical feature has a status and evidence; no code modified |
| 1. Core correctness | Engine, accounting, data chronology, causality | Hand-calculated tests pass; known leakage/invalid inputs are rejected |
| 2. Holdout and trials | Freeze candidate, atomic evaluation limit, full trial ledger | Holdout cannot be repeatedly used for selection; trial history is reproducible |
| 3. Portfolio parity | Shared validation contract and portfolio-level validation | Portfolio verdict is based on documented portfolio evidence and gates |
| 4. Statistical validation | Verify MC, WFO, sensitivity, DSR/PBO, null tests | Formula fixtures pass; limitations and sample adequacy are explicit |
| 5. Verdict and report | Hard gates, scorecard, provenance, output consistency | No fatal failure can be masked by score; exports agree |
| 6. Operational reliability | Cancellation, crash recovery, monitoring, safe downstream actions | Jobs end in unambiguous states; artifacts and logs are recoverable |
| 7. Controlled improvements | Optimize performance or add features only after evidence | Benchmarks show improvement without changing results unexpectedly |

**Rule for every phase:** if a feature exists and passes its tests, preserve it and move forward. If it exists but fails, fix it and rerun its tests. If it is partial, document the gap and complete it. If missing, add it only when justified by the architecture. Do not refactor unrelated components as part of a narrow fix.

---

## 6. Audit checklist

Use this checklist as the project progresses.

- [ ] Read-only source audit completed.
- [ ] Job lifecycle, subprocess isolation, cancellation, and crash recovery verified.
- [ ] Data quality, timestamp alignment, and dataset hashing verified.
- [ ] Strategy contract and causality checks verified.
- [ ] P&L, costs, equity, drawdown, and execution assumptions verified.
- [ ] Portfolio accounting and cross-symbol chronology verified.
- [ ] Every experiment trial is recorded and reproducible.
- [ ] Holdout isolation and evaluation limit are enforced under concurrency.
- [ ] WFO, Monte Carlo, sensitivity, DSR/PBO, and null tests independently tested.
- [ ] Hard-gate verdict logic is separate from scorecard weighting.
- [ ] Report/UI/export metrics agree with persisted results.
- [ ] AI suggestions and downstream integrations cannot bypass validation.
- [ ] Full relevant test suite passes after each approved change.

---

## 7. Final recommendation

CRAVE already has a broad set of the right architectural components. The main improvement should be **trustworthiness and consistency**, not feature count.

The safest sequence is:

**Audit → prove accounting and causality → protect holdout and trial lineage → unify portfolio validation → verify statistical methods → harden verdicts and reports → improve operations.**

This document is a target plan, not a claim that the current implementation has passed these checks. Final priorities should be updated after the read-only repository audit identifies which items are already correct, broken, partial, or missing.
