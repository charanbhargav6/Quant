# CRAVE Quant — Future Scope

## 1. Built-In AI Strategy Studio & Automated Converter (Option 3)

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
