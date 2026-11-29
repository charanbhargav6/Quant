"""
CRAVE -- Strategy Registry (Phase 6 — Live-Validated Strategies Only)
====================================================================
All registered live strategies that have passed 3-fold walk-forward
validation. Paper-only and INCONSISTENT strategies have been removed
from the registry.

Adapter->Asset mapping (core/trading_loop.py):
  orderflow_btc  -> BTCUSDT, ETHUSDT, SOLUSDT  (validated)
  trend_pa_forex -> EURUSD=X                   (WFO: STABLE)

ENFORCE_LIVE_READY_GATE: kill switch. Defaults to ON so unvalidated or
unrecognized strategies cannot execute live.
"""
import os

ENFORCE_LIVE_READY_GATE = os.environ.get("ENFORCE_LIVE_READY_GATE", "true").lower() == "true"

STRATEGY_DEFS = [
    {
        "id":   "orderflow_btc",
        "name": "OrderFlow — Crypto (BTC/ETH/SOL)",
        "description": (
            "Pure Order Flow footprint proxy. Trades volume-profile POC/VAH/VAL levels with delta confirmation. "
            "A+/A-grade signals only. PASSED 3-fold walk-forward on BTC-USD: 100% folds profitable, "
            "mean +0.417R ± 0.215 (Fold1 +0.635R, Fold2 +0.492R, Fold3 +0.125R). "
            "Concurrency limiter enforced (max 8 concurrent positions)."
        ),
        "instruments": ["BTC-USD", "ETH-USD", "SOL-USD"],
        "timeframe": "M15",
        "style": "Intraday",
        "backtest_period": "Jul–Aug 2026 (45 days, 3-fold WFO, verified)",
        "static_backtest": {
            "win_rate": 49.9, "profit_factor": None, "expectancy_r": 0.417,
            "expectancy_std": 0.215, "max_concurrent": 23, "trades_per_fold": "59–90", "rr": 2.0,
        },
        "live_ready": True,
    },
    {
        "id":   "trend_pa_forex",
        "name": "Trend/Price-Action — Forex (EURUSD)",
        "description": (
            "EMA50/200 trend filter + ADX strength gate + EMA21 pullback entries confirmed by Keltner, RSI, Stochastic. "
            "Phase 4 WFO result: STABLE — 100% of folds profitable. "
            "Mean edge +0.191R ± 0.095. Approved for live trading."
        ),
        "instruments": ["EURUSD=X"],
        "timeframe": "M15",
        "style": "Intraday",
        "backtest_period": "Jul–Aug 2026 (45 days, 3-fold WFO, STABLE verdict)",
        "static_backtest": {
            "win_rate": 36.1, "profit_factor": None, "expectancy_r": 0.191,
            "expectancy_std": 0.095, "trades_per_fold": "88–106", "rr": 2.0,
        },
        "live_ready": True,
    },
]

_CRYPTO_ALIASES = {
    "BTCUSDT": "BTC-USD", "BTCUSD": "BTC-USD",
    "ETHUSDT": "ETH-USD", "ETHUSD": "ETH-USD",
    "SOLUSDT": "SOL-USD", "SOLUSD": "SOL-USD",
}


def is_live_ready(strategy_id: str) -> bool:
    """Return True only when strategy_id is explicitly marked live_ready.

    Respects ENFORCE_LIVE_READY_GATE: unknown or unvalidated strategies are
    rejected rather than silently treated as approved.
    """
    if not ENFORCE_LIVE_READY_GATE:
        return True
    for s in STRATEGY_DEFS:
        if s["id"] == strategy_id:
            return bool(s.get("live_ready", False))
    return False


def get_strategy(strategy_id: str) -> dict:
    """Return the registry entry for strategy_id, or empty dict."""
    for s in STRATEGY_DEFS:
        if s["id"] == strategy_id:
            return s
    return {}


def get_strategy_for_symbol(symbol: str) -> dict:
    """Infer registered strategy definition from a symbol (or broker alias)."""
    norm = _CRYPTO_ALIASES.get(str(symbol or "").upper(), symbol)
    for s in STRATEGY_DEFS:
        if norm in (s.get("instruments") or []) or symbol in (s.get("instruments") or []):
            return s
    return {}
