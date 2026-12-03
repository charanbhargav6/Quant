"""
Optional execution/regime gates extracted from the legacy harness so the core
backtest engine has zero runtime imports from backtesting.verify_hybrid_backtest.
"""
from __future__ import annotations

import pandas as pd

DEFAULT_KILL_ZONES = {
    "london": {"start_utc": "07:00", "end_utc": "10:00", "instruments": "all"},
    "ny": {"start_utc": "12:00", "end_utc": "15:00", "instruments": "all"},
}


def get_struct_dir(df: pd.DataFrame, tf_name: str, window: int = 3) -> tuple[str, str]:
    """Causal swing-structure / EMA21 direction check on completed higher-timeframe bars."""
    if df is None or len(df) < 20:
        return "unknown", f"{tf_name} data unavailable"

    highs, lows = [], []
    for i in range(window, len(df) - window):
        if df["high"].iloc[i] == df["high"].iloc[i - window : i + window + 1].max():
            highs.append((i, df["high"].iloc[i]))
        if df["low"].iloc[i] == df["low"].iloc[i - window : i + window + 1].min():
            lows.append((i, df["low"].iloc[i]))

    if len(highs) < 2 or len(lows) < 2:
        close_p = df["close"].iloc[-1]
        ema21 = df["close"].ewm(span=21, adjust=False).mean().iloc[-1]
        above = close_p > ema21
        d = "bullish" if above else "bearish"
        return d, f"{tf_name} EMA21 {d}"

    last_high, prev_high = highs[-1][1], highs[-2][1]
    last_low, prev_low = lows[-1][1], lows[-2][1]
    confirmed = df["close"].iloc[-1]

    bullish_bos = confirmed > last_high
    bearish_bos = confirmed < last_low
    choch_bull = confirmed > last_high and prev_high > highs[-1][1]
    choch_bear = confirmed < last_low and prev_low < lows[-1][1]

    hh, ll = last_high > prev_high, last_low < prev_low
    hl, lh = last_low > prev_low, last_high < prev_high

    structure_bullish = bullish_bos or choch_bull or (hh and hl)
    structure_bearish = bearish_bos or choch_bear or (ll and lh)

    if structure_bullish and not structure_bearish:
        return "bullish", f"{tf_name} structure BULLISH"
    if structure_bearish and not structure_bullish:
        return "bearish", f"{tf_name} structure BEARISH"

    ema21 = df["close"].ewm(span=21, adjust=False).mean().iloc[-1]
    above = confirmed > ema21
    d = "bullish" if above else "bearish"
    return d, f"{tf_name} ranging, EMA21 {d}"


def in_kill_zone(ts, symbol: str) -> bool:
    """UTC session kill-zone filter (falls back to standalone windows if config absent)."""
    try:
        try:
            from config.config import KILL_ZONES as zones
        except Exception:
            zones = DEFAULT_KILL_ZONES
        t = pd.Timestamp(ts)
        t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
        hhmm = t.strftime("%H:%M")
        for zone in zones.values():
            insts = zone.get("instruments", "all")
            if insts != "all" and symbol not in insts:
                continue
            start, end = zone["start_utc"], zone["end_utc"]
            if start <= end:
                if start <= hhmm <= end:
                    return True
            else:
                if hhmm >= start or hhmm <= end:
                    return True
        return False
    except Exception:
        return True
