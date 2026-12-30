---
description: Core CRAVE engineering, UI reactivity, validation, and secret-hygiene invariants.
---

# CRAVE Workspace Guardrails

## 1. Security, Secrets & Promotion Gates
- **Never commit secrets**: Before every `git commit` or `git push`, verify `.env`, `*.pem`, `*.key`, `State/`, `Database/*.db`, and `backtesting/strategies_custom/*.py` are untracked and scan diffs for API keys/tokens. Stage explicit paths rather than blind `git add -A` when secret files exist locally.
- **Keep validation & safety gates intact**: Never bypass AST safety checks (`code_validator.py`), `holdout_isolate=True` for deployment/promotion decisions, or `X-CRAVE-Token` CSRF protection (`_guard()` / `/api/ui_token`).

## 2. Dashboard UI Mutations & Controls
- **Invalidate DataService caches on mutations**: Any `POST`, `PATCH`, or `DELETE` handler modifying strategies, presets, accounts, or backtests must call `DS.invalidate(...)` (and refresh `BacktestPage.refreshCaps()` / `loadHistory()` when mounted) before re-rendering so changes appear immediately without a browser reload.
- **Use CSRF-aware fetch**: Send all dashboard state-changing calls through `apiFetchWithCsrf` / `_apiFetch` with `Cache-Control: no-store`.
- **Keep `CraveSelect` & Light/Dark parity**: Dropdown updates must keep underlying `<select>.value` and `change` events synchronized, and any UI/chart change must remain legible in both `data-theme="dark"` and `data-theme="light"`.

## 3. Parity & Testing Discipline
- **Respect MQL5 execution rules**: Never optimize mode-switch enum parameters (`ParamSpec(..., tunable=False)`) and preserve broker DST/session alignment via `ctx.get("meta")`.
- **Isolate tests from live State**: In pytest, always monkeypatch `S.DB_PATH`, `S.RUNS_DIR`, `S.ROOT`, and `JobManager.start` instead of mutating live `State/` or spawning background runners.
