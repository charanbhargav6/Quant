"""
CRAVE — Persistent Operator Feature Toggles
===========================================
Thread-safe checkbox/mode state persisted in `State/feature_toggles.json`
so dashboard checkboxes control backtest stress tests, AI backtest review,
AI optimizer, market opportunity scanning, news trading mode, and risk guards.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
TOGGLES_FILE = ROOT / "State" / "feature_toggles.json"

_LOCK = threading.RLock()

DEFAULT_TOGGLES: Dict[str, Any] = {
    "strategy_stress_test": True,       # Run MC, Price-Path Null & stress checks on backtests
    "backtest_review": True,            # Trigger AI Council review after backtests
    "strategy_optimizer": True,         # Enable AI Strategy Optimizer & live agent workflow
    "market_scan": False,               # UniversalScanner 80+ asset opportunity discovery (alerts/backtest only)
    "news_trading_mode": "off",         # "off" | "paper" | "live"
    "news_blackout": True,              # Pause normal entries 5m before high-impact news (CPI/PPI/NFP/FOMC)
    "spread_spike_guard": True,         # Defer entries when live spread > 2.5x historical median spread
    "strategy_health_monitor": True,    # Hourly CUSUM + MC dd_p95 live strategy health auto-demote
}

_BOOL_KEYS = {
    "strategy_stress_test",
    "backtest_review",
    "strategy_optimizer",
    "market_scan",
    "news_blackout",
    "spread_spike_guard",
    "strategy_health_monitor",
}
_VALID_NEWS_MODES = {"off", "paper", "live"}


def _normalize(raw: dict) -> Dict[str, Any]:
    out = dict(DEFAULT_TOGGLES)
    if isinstance(raw, dict):
        for k in _BOOL_KEYS:
            if k in raw:
                out[k] = bool(raw[k])
        mode = str(raw.get("news_trading_mode", out["news_trading_mode"])).strip().lower()
        if mode in _VALID_NEWS_MODES:
            out["news_trading_mode"] = mode
        if raw.get("updated_at"):
            out["updated_at"] = str(raw["updated_at"])
    return out


def get_toggles() -> Dict[str, Any]:
    """Return all operator feature toggles from disk (or defaults)."""
    with _LOCK:
        if TOGGLES_FILE.exists():
            try:
                raw = json.loads(TOGGLES_FILE.read_text(encoding="utf-8"))
                return _normalize(raw)
            except Exception:
                pass
        return dict(DEFAULT_TOGGLES)


def get_toggle(key: str, default: Any = None) -> Any:
    """Return a single feature toggle value."""
    toggles = get_toggles()
    if key in toggles:
        return toggles[key]
    return DEFAULT_TOGGLES.get(key, default)


def is_enabled(key: str, default: bool = False) -> bool:
    """Return boolean toggle value (for news_trading_mode, True when != 'off')."""
    val = get_toggle(key, default)
    if key == "news_trading_mode":
        return str(val).lower() in ("paper", "live")
    return bool(val)


def update_toggles(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and atomically persist partial toggle updates."""
    with _LOCK:
        cur = get_toggles()
        if isinstance(patch, dict):
            for k in _BOOL_KEYS:
                if k in patch:
                    cur[k] = bool(patch[k])
            if "news_trading_mode" in patch:
                mode = str(patch["news_trading_mode"] or "off").strip().lower()
                if mode not in _VALID_NEWS_MODES:
                    raise ValueError(f"news_trading_mode must be one of {sorted(_VALID_NEWS_MODES)}")
                cur["news_trading_mode"] = mode
        cur["updated_at"] = datetime.now(timezone.utc).isoformat()
        TOGGLES_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = TOGGLES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
        os.replace(tmp, TOGGLES_FILE)
        return cur
