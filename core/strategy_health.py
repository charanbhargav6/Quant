"""
Strategy Live Health & Auto-Demotion Monitor
============================================
Monitors rolling live R-multiples and drawdown per `strategy_id` against
statistical drift bounds (and Phase 2 Monte Carlo p95 drawdown when available).
Automatically disables decaying/breaching strategies via `strategy_registry`.
"""
from __future__ import annotations

import logging
from typing import Optional, Dict, Any, List
import numpy as np

logger = logging.getLogger("crave.strategy_health")


def _max_dd_r(r_vals: List[float]) -> float:
    if not r_vals:
        return 0.0
    cum = np.cumsum(np.asarray(r_vals, dtype=float))
    peak = np.maximum.accumulate(np.maximum(cum, 0.0))
    return float(np.max(peak - cum))


def _cusum_negative_drift(r_vals: List[float], ref_exp: float = 0.0, slack: float = 0.05) -> float:
    """One-sided tabular CUSUM accumulating sustained negative expectancy drift in R."""
    s = 0.0
    peak = 0.0
    for r in r_vals:
        s = max(0.0, s + (ref_exp - slack - float(r)))
        if s > peak:
            peak = s
    return float(peak)


def _lookup_mc_dd_limit_r(strategy_id: str) -> Optional[float]:
    """Derive dynamic R-drawdown bound from the latest completed backtest's Monte Carlo dd_p95."""
    try:
        from backtesting.pipeline import store as _bt_store
        for j in _bt_store.list_jobs(50):
            sref = str(j.get("strategy_ref") or "")
            if j.get("status") != "completed":
                continue
            if strategy_id not in (sref, sref.split(":", 1)[-1]):
                continue
            snap = _bt_store.read_snapshot(j["id"]) or {}
            mc_m = ((snap.get("phases") or {}).get("monte_carlo") or {}).get("metrics") or {}
            dd95_pct = max(
                float(((mc_m.get("iid") or {}).get("dd_p95")) or 0.0),
                float(((mc_m.get("block") or {}).get("dd_p95")) or 0.0),
            )
            risk_f = float((((snap.get("provenance") or {}).get("settings") or {}).get("risk_per_trade")) or 0.01)
            if dd95_pct > 0 and risk_f > 0:
                return round(max(4.0, min(25.0, (dd95_pct / 100.0) / risk_f)), 2)
    except Exception:
        pass
    return None


def evaluate_strategy_health(
    strategy_id: str,
    *,
    db=None,
    min_trades: int = 15,
    min_expectancy_r: float = -0.35,
    max_dd_r_limit: Optional[float] = None,
    auto_demote: bool = True,
) -> Dict[str, Any]:
    """Evaluate rolling live trades for `strategy_id` and auto-disable if degraded."""
    if db is None:
        from core.database_manager import db as _db
        db = _db

    eff_dd_limit = float(max_dd_r_limit) if max_dd_r_limit is not None else (_lookup_mc_dd_limit_r(strategy_id) or 8.0)

    rows = db.query(
        "SELECT r_multiple, close_time FROM trades "
        "WHERE strategy_id=? AND r_multiple IS NOT NULL "
        "ORDER BY close_time ASC LIMIT 100",
        (strategy_id,),
    )
    r_vals = [float(r["r_multiple"]) for r in rows if r.get("r_multiple") is not None]
    n = len(r_vals)
    if n < min_trades:
        return {
            "strategy_id": strategy_id,
            "status": "insufficient_sample",
            "trades": n,
            "healthy": True,
            "demoted": False,
            "effective_max_dd_r_limit": eff_dd_limit,
        }

    recent = r_vals[-30:]
    exp_r = float(np.mean(recent))
    dd_r = _max_dd_r(recent)
    cusum_neg = _cusum_negative_drift(recent)
    early_warning = bool(cusum_neg >= 3.0)
    breach_reason = ""
    if exp_r < min_expectancy_r:
        breach_reason = f"Rolling live expectancy {exp_r:+.3f}R < {min_expectancy_r:+.3f}R over {len(recent)} trades"
    elif dd_r > eff_dd_limit:
        breach_reason = f"Rolling live drawdown {dd_r:.2f}R > {eff_dd_limit:.2f}R limit"

    demoted = False
    if breach_reason and auto_demote:
        try:
            from core.strategy_registry import set_strategy_enabled
            set_strategy_enabled(strategy_id, False)
            demoted = True
            logger.critical(f"[StrategyHealth] Auto-disabled '{strategy_id}': {breach_reason}")
            try:
                from interfaces.telegram_interface import tg
                tg.send(
                    f"🛑 <b>STRATEGY AUTO-DEMOTED</b>\n"
                    f"Strategy: <code>{strategy_id}</code>\n"
                    f"Reason: {breach_reason}"
                )
            except Exception:
                pass
        except Exception as e:
            logger.error(f"[StrategyHealth] Auto-demote failed for {strategy_id}: {e}")

    return {
        "strategy_id": strategy_id,
        "status": "degraded" if breach_reason else ("warning" if early_warning else "healthy"),
        "trades": n,
        "rolling_expectancy_r": round(exp_r, 4),
        "rolling_max_dd_r": round(dd_r, 3),
        "cusum_neg_r": round(cusum_neg, 3),
        "early_warning": early_warning,
        "effective_max_dd_r_limit": eff_dd_limit,
        "healthy": not bool(breach_reason),
        "demoted": demoted,
        "reason": breach_reason or ("Early negative drift warning" if early_warning else "OK"),
    }


def check_all_strategy_health(db=None, auto_demote: bool = True) -> List[Dict[str, Any]]:
    """Evaluate all enabled live-ready strategies."""
    from core.strategy_registry import list_strategies
    reports = []
    for st in list_strategies():
        if not st.get("enabled") or not st.get("live_ready"):
            continue
        sid = st.get("id")
        if sid:
            reports.append(evaluate_strategy_health(sid, db=db, auto_demote=auto_demote))
    return reports
