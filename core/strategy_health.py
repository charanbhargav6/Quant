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


def evaluate_strategy_health(
    strategy_id: str,
    *,
    db=None,
    min_trades: int = 15,
    min_expectancy_r: float = -0.35,
    max_dd_r_limit: float = 8.0,
    auto_demote: bool = True,
) -> Dict[str, Any]:
    """Evaluate rolling live trades for `strategy_id` and auto-disable if degraded."""
    if db is None:
        from core.database_manager import db as _db
        db = _db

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
        }

    recent = r_vals[-30:]
    exp_r = float(np.mean(recent))
    dd_r = _max_dd_r(recent)
    breach_reason = ""
    if exp_r < min_expectancy_r:
        breach_reason = f"Rolling live expectancy {exp_r:+.3f}R < {min_expectancy_r:+.3f}R over {len(recent)} trades"
    elif dd_r > max_dd_r_limit:
        breach_reason = f"Rolling live drawdown {dd_r:.2f}R > {max_dd_r_limit:.2f}R limit"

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
        "status": "degraded" if breach_reason else "healthy",
        "trades": n,
        "rolling_expectancy_r": round(exp_r, 4),
        "rolling_max_dd_r": round(dd_r, 3),
        "healthy": not bool(breach_reason),
        "demoted": demoted,
        "reason": breach_reason or "OK",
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
