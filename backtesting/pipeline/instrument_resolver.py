"""
backtesting/pipeline/instrument_resolver.py
============================================
Resolves which instruments to use for a strategy when the user has not explicitly
specified them, based on the requested market or falling back to a small diversified
benchmark basket.

Usage:
    from backtesting.pipeline.instrument_resolver import resolve_instruments

    instruments = resolve_instruments("forex", [])          # → ["EURUSD=X", "GBPUSD=X"]
    instruments = resolve_instruments("auto", [])           # → AUTO_BASKET
    instruments = resolve_instruments("gold", ["XAUUSD=X"]) # → ["XAUUSD=X"]  (user wins)
"""
from __future__ import annotations

import logging

log = logging.getLogger("crave.instrument_resolver")

# ── benchmark sets per market ─────────────────────────────────────────────────
# Only includes instruments that are enabled in config.py
MARKET_BENCHMARKS: dict[str, list[str]] = {
    "forex":    ["EURUSD=X", "GBPUSD=X"],
    "gold":     ["XAUUSD=X"],
    "crypto":   ["BTC-USD", "ETH-USD"],
    "silver":   ["XAGUSD=X"],
    "us_stocks": [],   # disabled — keep empty so we fall through to basket
    "india":    [],    # disabled
    "options":  [],    # disabled
}

# ── diversified auto-basket (used when market is unknown or "auto") ────────────
AUTO_BASKET: list[str] = ["EURUSD=X", "XAUUSD=X", "BTC-USD"]

# ── enabled markets (mirrors config.MARKETS enabled=True) ────────────────────
ENABLED_MARKETS: set[str] = {"forex", "gold", "crypto", "silver"}


def resolve_instruments(market: str, instruments: list[str], preferred_symbols=None) -> list[str]:
    """
    Return the instrument list for a strategy.

    Priority:
        1. User-specified instruments (non-empty list) → returned as-is (with preferred_symbols prioritised first if supplied)
        2. Market with known benchmarks                → MARKET_BENCHMARKS[market]
        3. "auto" or unknown / disabled market         → AUTO_BASKET

    Parameters
    ----------
    market            : market label from strategy spec, e.g. "forex", "gold", "auto"
    instruments       : user-provided list (may be empty / None)
    preferred_symbols : optional collection of symbols to prioritize when choosing from user instruments

    Returns
    -------
    list[str] : non-empty list of CRAVE ticker symbols
    """
    # 1. User explicitly chose instruments
    if instruments:
        if preferred_symbols:
            pref = [i for i in instruments if i in preferred_symbols]
            if pref:
                return pref + [i for i in instruments if i not in preferred_symbols]
        return list(instruments)

    # 2. Known enabled market with benchmarks
    m = (market or "").strip().lower()
    if m in ENABLED_MARKETS and MARKET_BENCHMARKS.get(m):
        result = MARKET_BENCHMARKS[m]
        log.debug("resolve_instruments: market=%s → %s", m, result)
        return result

    # 3. Fall back to auto basket
    log.debug("resolve_instruments: market=%s → AUTO_BASKET", m)
    return list(AUTO_BASKET)


def default_symbol(market: str, instruments: list[str], preferred_symbols=None) -> str:
    """
    Return the primary (first) symbol for a strategy.

    Equivalent to resolve_instruments(...)[0].
    """
    return resolve_instruments(market, instruments, preferred_symbols=preferred_symbols)[0]
