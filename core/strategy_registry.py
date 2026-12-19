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
# Intentionally empty so no negative-edge legacy strategies are auto-seeded;
# strategies are added explicitly via the Dashboard or StrategyRegistry API.
_INITIAL_SEED: List[dict] = []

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


def get_strategies_for_symbol(symbol: str, only_active: bool = False) -> List[dict]:
    """Return ALL strategies matching a symbol (or broker alias).

    When only_active=True, filters to strategies that are enabled AND live_ready.
    Supports running 2+ independent strategies on the same symbol or account.
    """
    sym_u = str(symbol or "").upper()
    equiv = _SYMBOL_EQUIV.get(sym_u, {symbol, _CRYPTO_ALIASES.get(sym_u, symbol)})
    matched: List[dict] = []
    for s in _ensure_store():
        if only_active:
            if not s.get("enabled", True):
                continue
            if ENFORCE_LIVE_READY_GATE and not s.get("live_ready", False):
                continue
        ins = set(s.get("instruments") or [])
        if ins & equiv:
            matched.append(dict(s))
    return matched


def get_strategy_for_symbol(symbol: str, only_active: bool = False) -> dict:
    """Infer primary strategy definition from a symbol (or broker alias)."""
    matches = get_strategies_for_symbol(symbol, only_active=only_active)
    return matches[0] if matches else {}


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

    # Clean up uploaded custom .py file if present and no other strategy shares it
    deleted_file = None
    adapter = str(target.get("adapter") or "")
    cid = adapter.split(":", 1)[1] if adapter.startswith("custom:") else ""
    candidates_to_unlink = []
    if cid and cid != "ema_cross_smoke":
        candidates_to_unlink.append(CUSTOM_STRAT_DIR / f"{cid}.py")
    if target.get("py_file"):
        candidates_to_unlink.append(Path(target["py_file"]))

    referenced_paths = set()
    for other in remaining:
        oad = str(other.get("adapter") or "")
        if oad.startswith("custom:"):
            ocid = oad.split(":", 1)[1]
            try:
                referenced_paths.add((CUSTOM_STRAT_DIR / f"{ocid}.py").resolve())
            except Exception:
                pass
        if other.get("py_file"):
            try:
                referenced_paths.add(Path(other["py_file"]).resolve())
            except Exception:
                pass

    for p in candidates_to_unlink:
        try:
            rp = p.resolve()
            if (
                CUSTOM_STRAT_DIR.resolve() in rp.parents
                and rp.name != "ema_cross_smoke.py"
                and rp.exists()
                and rp not in referenced_paths
            ):
                rp.unlink()
                deleted_file = rp.name
                break
        except Exception:
            pass

    return {"ok": True, "deleted_id": sid, "deleted_file": deleted_file}


# Populate STRATEGY_DEFS on module import
_ensure_store()
