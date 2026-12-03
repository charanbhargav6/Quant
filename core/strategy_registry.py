"""
CRAVE -- Unified Dynamic Strategy Registry
==========================================
Single source of truth for ALL strategies (validated live strategies,
plain-English candidates, and uploaded Python strategies), persisted in
`State/strategies.json` rather than hardcoded in Python source.

Every strategy supports:
  - enable / disable (`enabled` flag — disabled strategies never take trades)
  - delete (`delete_strategy()` — removes from JSON store and cleans custom .py)
  - live-ready gating (`is_live_ready()` requires BOTH `enabled` and `live_ready`)
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
STRATEGIES_FILE = ROOT / "State" / "strategies.json"
LEGACY_CANDIDATES_FILE = ROOT / "State" / "strategy_candidates.json"
CUSTOM_STRAT_DIR = ROOT / "backtesting" / "strategies_custom"

ENFORCE_LIVE_READY_GATE = os.environ.get("ENFORCE_LIVE_READY_GATE", "true").lower() == "true"

_LOCK = threading.RLock()

# Initial seed used ONLY when State/strategies.json does not exist yet.
# Once created, State/strategies.json is the sole source of truth so any
# strategy can be edited, disabled, or deleted without touching Python code.
_INITIAL_SEED: List[dict] = [
    {
        "id": "orderflow_btc",
        "name": "OrderFlow — Crypto (BTC/ETH/SOL)",
        "description": (
            "Pure Order Flow footprint proxy. Trades volume-profile POC/VAH/VAL levels with delta confirmation. "
            "A+/A-grade signals only. PASSED 3-fold walk-forward on BTC-USD: 100% folds profitable, "
            "mean +0.417R ± 0.215 (Fold1 +0.635R, Fold2 +0.492R, Fold3 +0.125R). "
            "Concurrency limiter enforced (max 8 concurrent positions)."
        ),
        "adapter": "orderflow",
        "market": "crypto",
        "instruments": ["BTC-USD", "ETH-USD", "SOL-USD"],
        "timeframe": "M15",
        "style": "Intraday",
        "backtest_period": "Jul–Aug 2026 (45 days, 3-fold WFO, verified)",
        "static_backtest": {
            "win_rate": 49.9,
            "profit_factor": None,
            "expectancy_r": 0.417,
            "expectancy_std": 0.215,
            "max_concurrent": 23,
            "trades_per_fold": "59–90",
            "rr": 2.0,
        },
        "enabled": True,
        "live_ready": True,
        "status": "live_ready",
        "source": "seed",
    },
    {
        "id": "trend_pa_forex",
        "name": "Trend/Price-Action — Forex (EURUSD)",
        "description": (
            "EMA50/200 trend filter + ADX strength gate + EMA21 pullback entries confirmed by Keltner, RSI, Stochastic. "
            "Phase 4 WFO result: STABLE — 100% of folds profitable. "
            "Mean edge +0.191R ± 0.095. Approved for live trading."
        ),
        "adapter": "trend_pa",
        "market": "forex",
        "instruments": ["EURUSD=X"],
        "timeframe": "M15",
        "style": "Intraday",
        "backtest_period": "Jul–Aug 2026 (45 days, 3-fold WFO, STABLE verdict)",
        "static_backtest": {
            "win_rate": 36.1,
            "profit_factor": None,
            "expectancy_r": 0.191,
            "expectancy_std": 0.095,
            "trades_per_fold": "88–106",
            "rr": 2.0,
        },
        "enabled": True,
        "live_ready": True,
        "status": "live_ready",
        "source": "seed",
    },
]

_CRYPTO_ALIASES = {
    "BTCUSDT": "BTC-USD", "BTCUSD": "BTC-USD", "BTC-USD": "BTCUSDT",
    "ETHUSDT": "ETH-USD", "ETHUSD": "ETH-USD", "ETH-USD": "ETHUSDT",
    "SOLUSDT": "SOL-USD", "SOLUSD": "SOL-USD", "SOL-USD": "SOLUSDT",
}
_SYMBOL_EQUIV = {
    "BTCUSDT": {"BTCUSDT", "BTC-USD", "BTCUSD"},
    "BTC-USD": {"BTCUSDT", "BTC-USD", "BTCUSD"},
    "ETHUSDT": {"ETHUSDT", "ETH-USD", "ETHUSD"},
    "ETH-USD": {"ETHUSDT", "ETH-USD", "ETHUSD"},
    "SOLUSDT": {"SOLUSDT", "SOL-USD", "SOLUSD"},
    "SOL-USD": {"SOLUSDT", "SOL-USD", "SOLUSD"},
}

# Dynamic list kept in sync for backward compatibility with callers importing STRATEGY_DEFS
STRATEGY_DEFS: List[dict] = []


def _normalize_entry(raw: dict) -> dict:
    item = dict(raw)
    item.setdefault("enabled", True)
    item.setdefault("live_ready", False)
    item.setdefault("instruments", [])
    item.setdefault("timeframe", "M15")
    item.setdefault("style", "Intraday")
    item.setdefault("static_backtest", {})
    if not item.get("adapter"):
        sid = str(item.get("id", ""))
        if sid == "orderflow_btc":
            item["adapter"] = "orderflow"
        elif sid == "trend_pa_forex":
            item["adapter"] = "trend_pa"
    return item


def _atomic_write(path: Path, data: list):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _sync_legacy_candidates(items: List[dict]):
    """Keep State/strategy_candidates.json mirroring non-live/candidate entries for legacy readers."""
    try:
        cands = [dict(x) for x in items if not x.get("live_ready") or x.get("source") in ("spec", "upload", "council")]
        _atomic_write(LEGACY_CANDIDATES_FILE, cands)
    except Exception:
        pass


def _ensure_store() -> List[dict]:
    with _LOCK:
        if not STRATEGIES_FILE.exists():
            items = [_normalize_entry(s) for s in _INITIAL_SEED]
            seen = {s["id"] for s in items}
            if LEGACY_CANDIDATES_FILE.exists():
                try:
                    cands = json.loads(LEGACY_CANDIDATES_FILE.read_text(encoding="utf-8"))
                    for c in (cands if isinstance(cands, list) else []):
                        cid = c.get("id")
                        if cid and cid not in seen:
                            items.append(_normalize_entry(c))
                            seen.add(cid)
                except Exception:
                    pass
            _atomic_write(STRATEGIES_FILE, items)
            STRATEGY_DEFS[:] = items
            return items
        try:
            raw = json.loads(STRATEGIES_FILE.read_text(encoding="utf-8"))
            items = [_normalize_entry(s) for s in (raw if isinstance(raw, list) else [])]
        except Exception:
            items = []
        STRATEGY_DEFS[:] = items
        return items


def list_strategies() -> List[dict]:
    """Return all registered strategies from State/strategies.json."""
    return [dict(s) for s in _ensure_store()]


def save_strategies(items: List[dict]):
    with _LOCK:
        norm = [_normalize_entry(s) for s in items]
        _atomic_write(STRATEGIES_FILE, norm)
        _sync_legacy_candidates(norm)
        STRATEGY_DEFS[:] = norm


def is_live_ready(strategy_id: str) -> bool:
    """Return True only when strategy_id is BOTH enabled AND approved for live trading."""
    s = get_strategy(strategy_id)
    if not s:
        return not ENFORCE_LIVE_READY_GATE
    if not bool(s.get("enabled", True)):
        return False
    if not ENFORCE_LIVE_READY_GATE:
        return True
    return bool(s.get("live_ready", False))


def get_strategy(strategy_id: str) -> dict:
    """Return the registry entry for strategy_id, or empty dict."""
    for s in _ensure_store():
        if s.get("id") == strategy_id:
            return dict(s)
    return {}


def get_strategy_for_symbol(symbol: str, only_active: bool = False) -> dict:
    """Infer strategy definition from a symbol (or broker alias).

    When only_active=True, only returns a strategy that is enabled AND live_ready.
    """
    sym_u = str(symbol or "").upper()
    equiv = _SYMBOL_EQUIV.get(sym_u, {symbol, _CRYPTO_ALIASES.get(sym_u, symbol)})
    for s in _ensure_store():
        if only_active:
            if not s.get("enabled", True):
                continue
            if ENFORCE_LIVE_READY_GATE and not s.get("live_ready", False):
                continue
        ins = set(s.get("instruments") or [])
        if ins & equiv:
            return dict(s)
    return {}


def add_strategy(spec: dict) -> dict:
    """Insert or replace a strategy entry in State/strategies.json."""
    with _LOCK:
        items = _ensure_store()
        entry = _normalize_entry(spec)
        if not entry.get("created_at"):
            entry["created_at"] = datetime.now(timezone.utc).isoformat()
        items = [x for x in items if x.get("id") != entry.get("id")]
        items.append(entry)
        save_strategies(items)
        return dict(entry)


def update_strategy(strategy_id: str, **fields) -> Optional[dict]:
    """Update fields on a strategy entry in State/strategies.json."""
    with _LOCK:
        items = _ensure_store()
        for i, s in enumerate(items):
            if s.get("id") == strategy_id:
                updated = _normalize_entry({**s, **fields})
                items[i] = updated
                save_strategies(items)
                return dict(updated)
    return None


def set_strategy_enabled(strategy_id: str, enabled: bool) -> Optional[dict]:
    """Enable or disable a strategy (disabled strategies never execute trades)."""
    return update_strategy(strategy_id, enabled=bool(enabled))


def delete_strategy(strategy_id: str) -> dict:
    """Permanently delete a strategy from State/strategies.json (and custom .py file if uploaded)."""
    sid = str(strategy_id or "").strip()
    if not sid or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", sid):
        return {"ok": False, "error": "Invalid strategy ID"}

    with _LOCK:
        items = _ensure_store()
        target = next((s for s in items if s.get("id") == sid), None)
        if not target:
            return {"ok": False, "error": f"Strategy '{sid}' not found"}

        remaining = [s for s in items if s.get("id") != sid]
        save_strategies(remaining)

    # Clean up uploaded custom .py file if present (never delete shipped smoke file)
    deleted_file = None
    adapter = str(target.get("adapter") or "")
    cid = adapter.split(":", 1)[1] if adapter.startswith("custom:") else ""
    candidates_to_unlink = []
    if cid and cid != "ema_cross_smoke":
        candidates_to_unlink.append(CUSTOM_STRAT_DIR / f"{cid}.py")
    if target.get("py_file"):
        candidates_to_unlink.append(Path(target["py_file"]))

    for p in candidates_to_unlink:
        try:
            rp = p.resolve()
            if CUSTOM_STRAT_DIR.resolve() in rp.parents and rp.name != "ema_cross_smoke.py" and rp.exists():
                rp.unlink()
                deleted_file = rp.name
                break
        except Exception:
            pass

    return {"ok": True, "deleted_id": sid, "deleted_file": deleted_file}


# Populate STRATEGY_DEFS on module import
_ensure_store()
