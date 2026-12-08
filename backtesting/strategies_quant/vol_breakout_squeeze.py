"""
Volatility Compression / Expansion Squeeze Breakout Strategy
==========================================================
Detects Bollinger Band compression inside Keltner Channels (TTM-style squeeze)
followed by directional momentum expansion during active trading hours.
Strictly causal (thresholds lagged by 1 bar), with ATR trailing stops.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


def _wilder_atr(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, period: int = 14) -> np.ndarray:
    prev_c = np.r_[cl[0], cl[:-1]]
    tr = np.maximum.reduce([hi - lo, np.abs(hi - prev_c), np.abs(lo - prev_c)])
    return pd.Series(tr).ewm(alpha=1.0 / max(1, period), adjust=False).mean().to_numpy(dtype=float)


class VolBreakoutSqueezeStrategy(Strategy):
    key = "vol_breakout_squeeze"
    label = "Volatility Squeeze Breakout (ATR Trail)"
    TIMEFRAME = "15m"
    GATE_POLICY = "agnostic"
    ALLOW_REVERSAL = False
    PARTIAL_STAGES = []
    EXECUTION_RULES = {
        "use_bias": False,
        "use_mtf": False,
        "use_legacy_gates": False,
        "enforce_kill_zones": False,
        "min_rr": 1.5,
        "max_open": 1,
    }
    PARAMS = (
        ParamSpec("bb_len", 20, 12, 36, 4, "int"),
        ParamSpec("bb_std", 2.0, 1.5, 2.8, 0.25, "float"),
        ParamSpec("kc_mult", 1.5, 1.0, 2.25, 0.25, "float"),
        ParamSpec("squeeze_bars", 4, 2, 10, 2, "int"),
        ParamSpec("sl_atr_mult", 1.75, 1.0, 3.0, 0.25, "float"),
        ParamSpec("trail_atr_mult", 2.25, 1.25, 3.5, 0.25, "float"),
        ParamSpec("max_hold_bars", 64, 24, 128, 16, "int"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        out.trail_atr_mult = np.full(n, np.nan, dtype=float)
        out.max_hold_bars = np.full(n, np.nan, dtype=float)
        out.size_mult = np.ones(n, dtype=float)
        if n < 60:
            return out

        bb_len = int(self.params["bb_len"])
        bb_std = float(self.params["bb_std"])
        kc_mult = float(self.params["kc_mult"])
        sq_bars = int(self.params["squeeze_bars"])
        sl_mult = float(self.params["sl_atr_mult"])
        tr_mult = float(self.params["trail_atr_mult"])
        max_hold = float(self.params["max_hold_bars"])

        hi = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
        lo = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
        cl = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
        cl_s = pd.Series(cl)

        atr = _wilder_atr(hi, lo, cl, 14)
        mid = cl_s.rolling(bb_len, min_periods=bb_len).mean().to_numpy(dtype=float)
        sd = cl_s.rolling(bb_len, min_periods=bb_len).std(ddof=0).to_numpy(dtype=float)

        bb_hi = mid + bb_std * sd
        bb_lo = mid - bb_std * sd
        kc_hi = mid + kc_mult * atr
        kc_lo = mid - kc_mult * atr

        in_squeeze = (bb_hi < kc_hi) & (bb_lo > kc_lo)
        # Squeeze must have persisted for >= sq_bars up through bar j-1
        sq_count = pd.Series(in_squeeze.astype(float)).rolling(sq_bars, min_periods=sq_bars).sum().shift(1).to_numpy(dtype=float)

        # Prior Donchian range lagged by 1 bar for clean breakout trigger
        prior_hi = pd.Series(hi).rolling(bb_len, min_periods=bb_len).max().shift(1).to_numpy(dtype=float)
        prior_lo = pd.Series(lo).rolling(bb_len, min_periods=bb_len).min().shift(1).to_numpy(dtype=float)

        # Optional session filter: active Liquid hours (06:00 - 20:00 UTC) when time column exists
        if "time" in df.columns:
            hrs = pd.to_datetime(df["time"], utc=True).dt.hour.to_numpy(dtype=int)
            sess_ok = (hrs >= 6) & (hrs <= 20)
        else:
            sess_ok = np.ones(n, dtype=bool)

        start = max(bb_len + sq_bars + 2, 30)
        for j in range(start, n):
            atr_j = atr[j]
            if not (np.isfinite(atr_j) and atr_j > 0 and sess_ok[j]):
                continue
            if not (np.isfinite(sq_count[j]) and sq_count[j] >= sq_bars):
                continue
            if np.isfinite(prior_hi[j]) and cl[j] > prior_hi[j] and cl[j] > mid[j]:
                out.direction[j] = 1
                out.risk_dist[j] = sl_mult * atr_j
                out.trail_atr_mult[j] = tr_mult
                out.max_hold_bars[j] = max_hold
                out.conf[j] = 75.0
                out.grade[j] = 2
            elif np.isfinite(prior_lo[j]) and cl[j] < prior_lo[j] and cl[j] < mid[j]:
                out.direction[j] = -1
                out.risk_dist[j] = sl_mult * atr_j
                out.trail_atr_mult[j] = tr_mult
                out.max_hold_bars[j] = max_hold
                out.conf[j] = 75.0
                out.grade[j] = 2

        return out
