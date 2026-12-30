---
name: mql5-strategy-parity
description: >-
  Use when converting, debugging, or auditing MQL5 Expert Advisors (.mq5) and .set
  preset bundles into CRAVE Python strategies, or comparing CRAVE backtest results
  against MetaTrader 5 Strategy Tester reports.
---

# MQL5 to CRAVE Strategy Parity Workflow

## Conversion Checklist
1. **No Truncation**: Pass the full `.mq5` source with `task="code"` and generous output/timeout bounds (`intelligence/llm_router.py` `GEMINI_CODE_CANDIDATES`).
2. **Order & Execution Parity**:
   - Port Stop/Limit breakout entries (`BuyStop`/`SellStop` / OCO brackets) using `order_type=2` and `alt_order_type=2` instead of converting them into market orders.
   - Align signal evaluation to completed bar close timestamps (`+ step_ns`) to match MT5 `OnTick` new-bar execution and avoid lookahead.
   - Port Stop/Target sizing (`StopCalcMode == 2`, ATR/points conversion) symmetrically for Long and Short sides.
3. **Broker DST & Session Alignment**:
   - Read broker DST rules and UTC offset from `ctx.get("meta")` (`server_dst_rule`, `server_utc_offset_winter`) so DST transitions adjust automatically without overriding `.set` explicit values.
4. **Parameter & Multi-Timeframe Hygiene**:
   - Mark boolean toggles, enum mode switches, and fixed EA group switches with `tunable=False` (`is_param_tunable` skips them during Phase 4 Sensitivity sweeps).
   - Store per-asset `.set` parameters in `params_by_symbol` (`timeframe`, `risk_per_trade`, `params`) so multi-asset runs honor each asset's declared timeframe rather than forcing one timeframe across all assets.

## Verification Against MT5
1. Run two comparable CRAVE checks:
   - **Zero-Cost vs With-Costs Dual Timeline**: Compare `Without Costs` (`apply_costs=False`) vs `With Costs` in the Overview Equity Chart to separate strategy-logic differences from spread/commission/slippage drag.
   - **MT5 Native Execution (`engine_mode="mt5_native"`)**: Compare CRAVE simulation against compiled `.ex5` + `.set` execution on the exact same date range, deposit, leverage, and risk %.
2. Verify multi-timeframe strategy & parity unit tests pass:
   - `pytest -q tests/test_multitimeframe_ea.py tests/test_ea_parity_and_ui.py tests/test_presets_and_bundles.py`
