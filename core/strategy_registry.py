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


def _symbol_equiv_set(symbol: str) -> set:
    sym_u = str(symbol or "").upper()
    if sym_u in _SYMBOL_EQUIV:
        return set(_SYMBOL_EQUIV[sym_u])
    s = {symbol, sym_u, _CRYPTO_ALIASES.get(sym_u, symbol)}
    try:
        from core.set_parser import normalize_symbol_key
        canon = normalize_symbol_key(symbol)
        if canon:
            s.add(canon)
    except Exception:
        pass
    return s


def _normalize_preset(sym: str, raw: dict, default_tf: str = "") -> dict:
    p = dict(raw or {})
    tf = str(p.get("timeframe") or default_tf or "").strip()
    try:
        from core.set_parser import normalize_timeframe_label
        norm_tf = normalize_timeframe_label(tf, tf.lower())
    except Exception:
        norm_tf = tf.lower()
    return {
        "timeframe": norm_tf or str(default_tf or "15m").strip().lower(),
        "params": dict(p.get("params") or {}),
        "source_set": str(p.get("source_set") or ""),
        "ranges": dict(p.get("ranges") or {}) if isinstance(p.get("ranges"), dict) else {},
        "unmatched_keys": list(p.get("unmatched_keys") or []),
        "enabled": bool(p.get("enabled", True)),
        "live_ready": bool(p.get("live_ready", False)),
        "status": str(p.get("status") or ("live_ready" if p.get("live_ready") else "pending_backtest")),
        **({"promoted_job_id": p["promoted_job_id"]} if p.get("promoted_job_id") else {}),
        **({"promoted_at": p["promoted_at"]} if p.get("promoted_at") else {}),
        **({"risk_per_trade": p["risk_per_trade"]} if p.get("risk_per_trade") is not None else {}),
    }


def _normalize_entry(raw: dict) -> dict:
    item = dict(raw)
    item.setdefault("enabled", True)
    item.setdefault("live_ready", False)
    item.setdefault("instruments", [])
    raw_tf = str(item.get("timeframe") or "15m").strip()
    try:
        from core.set_parser import normalize_timeframe_label
        item["timeframe"] = normalize_timeframe_label(raw_tf, raw_tf.lower()) or "15m"
    except Exception:
        item["timeframe"] = raw_tf.lower() or "15m"
    item.setdefault("style", "Intraday")
    item.setdefault("static_backtest", {})
    pbs = item.get("params_by_symbol")
    if isinstance(pbs, dict) and pbs:
        norm_pbs: Dict[str, dict] = {}
        for k, v in pbs.items():
            try:
                from core.set_parser import normalize_symbol_key
                ck = normalize_symbol_key(k) or str(k).strip()
            except Exception:
                ck = str(k).strip()
            if ck and isinstance(v, dict):
                norm_pbs[ck] = _normalize_preset(ck, v, default_tf=str(item.get("timeframe") or "15m"))
        item["params_by_symbol"] = norm_pbs
        # Ensure instruments list includes every preset symbol
        merged_ins = list(dict.fromkeys([*(item.get("instruments") or []), *norm_pbs.keys()]))
        item["instruments"] = merged_ins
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


def get_symbol_preset(strategy: Optional[dict], symbol: Optional[str]) -> Optional[dict]:
    """Return the per-symbol preset dict (params, timeframe, enabled, live_ready) if configured."""
    if not strategy or not symbol:
        return None
    pbs = strategy.get("params_by_symbol")
    if not isinstance(pbs, dict) or not pbs:
        return None
    if symbol in pbs:
        return dict(pbs[symbol])
    equiv = _symbol_equiv_set(symbol)
    for k, v in pbs.items():
        if k in equiv or (_symbol_equiv_set(k) & equiv):
            return dict(v)
    return None


def get_symbol_preset_key(strategy: Optional[dict], symbol: Optional[str]) -> Optional[str]:
    """Return the exact key in params_by_symbol matching symbol (handling aliases)."""
    if not strategy or not symbol:
        return None
    pbs = strategy.get("params_by_symbol")
    if not isinstance(pbs, dict) or not pbs:
        return None
    if symbol in pbs:
        return symbol
    equiv = _symbol_equiv_set(symbol)
    for k in pbs.keys():
        if k in equiv or (_symbol_equiv_set(k) & equiv):
            return k
    return None


def get_symbol_timeframe(strategy: Optional[dict], symbol: Optional[str], fallback: str = "15m") -> str:
    """Resolve effective timeframe for (strategy, symbol) — per-asset preset wins over strategy default."""
    raw_tf = ""
    preset = get_symbol_preset(strategy, symbol)
    if preset and preset.get("timeframe"):
        raw_tf = str(preset["timeframe"]).strip()
    elif strategy and strategy.get("timeframe"):
        raw_tf = str(strategy["timeframe"]).strip()
    else:
        raw_tf = str(fallback or "15m").strip()
    try:
        from core.set_parser import normalize_timeframe_label
        return normalize_timeframe_label(raw_tf, raw_tf.lower()) or "15m"
    except Exception:
        return raw_tf.lower() or "15m"


def is_live_ready(strategy_id: str, symbol: Optional[str] = None) -> bool:
    """Return True only when strategy (and the specific symbol preset, if configured) is enabled AND live_ready."""
    s = get_strategy(strategy_id)
    if not s:
        return not ENFORCE_LIVE_READY_GATE
    if not bool(s.get("enabled", True)):
        return False
    pbs = s.get("params_by_symbol")
    if symbol and isinstance(pbs, dict) and pbs:
        preset = get_symbol_preset(s, symbol)
        if preset is None:
            return False
        if not bool(preset.get("enabled", True)):
            return False
        if not ENFORCE_LIVE_READY_GATE:
            return True
        return bool(preset.get("live_ready", False))
    if not ENFORCE_LIVE_READY_GATE:
        return True
    if isinstance(pbs, dict) and pbs:
        return any(bool(p.get("enabled", True)) and bool(p.get("live_ready", False)) for p in pbs.values())
    return bool(s.get("live_ready", False))


def get_strategy(strategy_id: str) -> dict:
    """Return the registry entry for strategy_id, or empty dict."""
    for s in _ensure_store():
        if s.get("id") == strategy_id:
            return dict(s)
    return {}


def get_strategies_for_symbol(symbol: str, only_active: bool = False) -> List[dict]:
    """Return ALL strategies matching a symbol (or broker alias).

    When only_active=True, filters to strategies (and per-symbol presets, if configured)
    that are BOTH enabled AND live_ready. Supports running 2+ independent strategies on
    the same symbol or account.
    """
    equiv = _symbol_equiv_set(symbol)
    matched: List[dict] = []
    for s in _ensure_store():
        if only_active and not s.get("enabled", True):
            continue
        pbs = s.get("params_by_symbol")
        if isinstance(pbs, dict) and pbs:
            preset = get_symbol_preset(s, symbol)
            if preset is None:
                continue
            if only_active:
                if not bool(preset.get("enabled", True)):
                    continue
                if ENFORCE_LIVE_READY_GATE and not bool(preset.get("live_ready", False)):
                    continue
            matched.append(dict(s))
            continue
        if only_active and ENFORCE_LIVE_READY_GATE and not s.get("live_ready", False):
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


def upsert_symbol_preset(strategy_id: str, symbol: str, preset: dict) -> Optional[dict]:
    """Insert or update a per-symbol preset inside strategy.params_by_symbol."""
    try:
        from core.set_parser import normalize_symbol_key
        canon_sym = normalize_symbol_key(symbol) or str(symbol).strip()
    except Exception:
        canon_sym = str(symbol).strip()
    if not canon_sym:
        return None
    with _LOCK:
        items = _ensure_store()
        for i, s in enumerate(items):
            if s.get("id") != strategy_id:
                continue
            pbs = dict(s.get("params_by_symbol") or {})
            existing_key = get_symbol_preset_key(s, canon_sym) or canon_sym
            merged_raw = {**(pbs.get(existing_key) or {}), **(preset or {})}
            pbs[existing_key] = _normalize_preset(existing_key, merged_raw, default_tf=str(s.get("timeframe") or "15m"))
            any_live = any(bool(p.get("live_ready", False)) for p in pbs.values())
            merged_ins = list(dict.fromkeys([*(s.get("instruments") or []), existing_key]))
            updated = _normalize_entry({
                **s,
                "params_by_symbol": pbs,
                "instruments": merged_ins,
                "live_ready": any_live,
                "status": "live_ready" if any_live else str(s.get("status") or "pending_backtest"),
            })
            items[i] = updated
            save_strategies(items)
            return dict(updated)
    return None


def delete_symbol_preset(strategy_id: str, symbol: str) -> Optional[dict]:
    """Remove a per-symbol preset from strategy.params_by_symbol."""
    with _LOCK:
        items = _ensure_store()
        for i, s in enumerate(items):
            if s.get("id") != strategy_id:
                continue
            pbs = dict(s.get("params_by_symbol") or {})
            key = get_symbol_preset_key(s, symbol)
            if not key or key not in pbs:
                return None
            pbs.pop(key, None)
            ins = [x for x in (s.get("instruments") or []) if x != key]
            any_live = any(bool(p.get("live_ready", False)) for p in pbs.values()) if pbs else bool(s.get("live_ready", False))
            updated = dict(s)
            if pbs:
                updated["params_by_symbol"] = pbs
            else:
                updated.pop("params_by_symbol", None)
            updated["instruments"] = ins
            updated["live_ready"] = any_live
            items[i] = _normalize_entry(updated)
            save_strategies(items)
            return dict(items[i])
    return None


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
