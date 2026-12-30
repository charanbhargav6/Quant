---
name: crave-ui-and-backtest-verify
description: >-
  Use when verifying CRAVE dashboard UI changes, interactive Chart.js backtest reports,
  CraveSelect dropdowns, HTML Tear Sheets, Light/Dark themes, or backtest pipeline tests
  on Windows.
---

# CRAVE UI & Backtest Verification Runbook

## 1. Static & Unit Regression Checks
1. Syntax-check modified dashboard JS files:
   - `node --check dashboard/js/components/crave-select.js`
   - `node --check dashboard/js/pages/backtest-page.js`
   - `node --check dashboard/js/account-selector.js`
2. Run core backtest, parity, and UI wiring suites:
   - `pytest -q tests/test_ea_parity_and_ui.py tests/test_multitimeframe_ea.py tests/test_presets_and_bundles.py tests/test_p0_fixes.py tests/test_mtf_validation_fixes.py tests/test_strategy_forge.py tests/test_backtest_p1_correctness.py tests/test_backtest_p7_equity_portfolio.py tests/test_backtest_p8_robustness_scorecard.py`

## 2. Isolated Headless Chrome Playwright Verification (Windows)
1. **Sandbox & Isolation Rules**:
   - Redirect `TMP` and `TEMP` env vars into a writable workspace/scratch temp subfolder before calling `sync_playwright()`.
   - Launch `p.chromium.launch(channel="chrome", headless=True)` against an ephemeral in-process Flask server (`127.0.0.1:0`) with JSON stubs and `add_init_script` rewriting `127.0.0.1:8765`.
   - Fulfill external hosts and `/stream` SSE routes with `204` to avoid external DNS hangs inside the sandbox.
2. **Required Functional & Visual Assertions**:
   - Confirm immediate DOM removal on strategy `DELETE` without `page.reload()`.
   - Confirm `CraveSelect` popovers open, filter, and update underlying `<select>.value`.
   - Confirm Overview `#bt-eq-canvas`, `$ Capital` / `R-Multiples` toggle, Monte Carlo (`#bt-mc-fan-canvas`, `#bt-mc-hist-canvas`), and WFO (`#bt-wfo-canvas`) render with positive dimensions.
   - Toggle Light & Dark themes (`#theme-toggle-btn`), capture screenshots of both, and inspect visually for contrast/overlap bugs.
   - Verify `/api/backtests/<job_id>/export?format=html` returns non-empty HTML (`Content-Type: text/html; charset=utf-8`).
   - Confirm `0` console errors, `0` page errors, and `0` HTTP `>= 400` responses before exiting cleanly (`sys.stdout.flush(); os._exit(0)`).
