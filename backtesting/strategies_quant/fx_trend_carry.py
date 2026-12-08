"""
Multi-Horizon Trend + Volatility-Targeted Sizing Strategy
=========================================================
Combines fast/slow EMA trend alignment with ADX-like directional persistence
and continuous inverse-volatility sizing (`size_mult = target_vol / realized_vol`).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


def _wilder_atr(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, period: int = 14) -> np.ndarray:
    prev_c = np.r_[cl[0], cl[:-1]]
    tr = np.maximum.reduce([hi - lo, np.abs(hi - prev_c), np.abs(lo - prev_c)])
    return pd.Series(tr).ewm(alpha=1.0 / max(1, period), adjust=False).mean().to_numpy(dtype=float)


class FxTrendVolTargetStrategy(Strategy):
    key = "fx_trend_vol_target"
    label = "Multi-Horizon Trend (Vol-Targeted)"
    TIMEFRAME = "1h"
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
        ParamSpec("ema_fast", 20, 10, 35, 5, "int"),
        ParamSpec("ema_slow", 60, 40, 120, 20, "int"),
        ParamSpec("roc_len", 24, 12, 48, 12, "int"),
        ParamSpec("sl_atr_mult", 2.0, 1.25, 3.0, 0.25, "float"),
        ParamSpec("trail_atr_mult", 2.75, 1.75, 4.0, 0.25, "float"),
        ParamSpec("target_vol_pct", 0.35, 0.20, 0.60, 0.05, "float"),
        ParamSpec("max_hold_bars", 96, 48, 168, 24, "int"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        out.trail_atr_mult = np.full(n, np.nan, dtype=float)
        out.exit_signal = np.zeros(n, dtype=np.int8)
        out.max_hold_bars = np.full(n, np.nan, dtype=float)
        out.size_mult = np.ones(n, dtype=float)
        if n < 130:
            return out

        ef_n = int(self.params["ema_fast"])
        es_n = int(self.params["ema_slow"])
        roc_n = int(self.params["roc_len"])
        sl_mult = float(self.params["sl_atr_mult"])
        tr_mult = float(self.params["trail_atr_mult"])
        tgt_vol = float(self.params["target_vol_pct"]) / 100.0
        max_hold = float(self.params["max_hold_bars"])

        hi = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
        lo = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
        cl = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
        cl_s = pd.Series(cl)

        atr = _wilder_atr(hi, lo, cl, 14)
        ema_f = cl_s.ewm(span=ef_n, adjust=False).mean().to_numpy(dtype=float)
        ema_s = cl_s.ewm(span=es_n, adjust=False).mean().to_numpy(dtype=float)
        roc = cl_s.pct_change(roc_n).to_numpy(dtype=float)

        # Realized bar volatility for inverse-volatility sizing
        log_ret = np.log(cl_s / cl_s.shift(1).replace(0.0, np.nan))
        rvol = log_ret.rolling(48, min_periods=20).std(ddof=1).to_numpy(dtype=float)

        start = max(es_n + 5, roc_n + 5, 60)
        for j in range(start, n):
            atr_j = atr[j]
            rv_j = rvol[j]
            if not (np.isfinite(atr_j) and atr_j > 0 and np.isfinite(rv_j) and rv_j > 1e-8):
                continue

            bull_now = ema_f[j] > ema_s[j] and cl[j] > ema_f[j] and roc[j] > 0
            bear_now = ema_f[j] < ema_s[j] and cl[j] < ema_f[j] and roc[j] < 0
            bull_prev = ema_f[j - 1] > ema_s[j - 1] and cl[j - 1] > ema_f[j - 1] and roc[j - 1] > 0
            bear_prev = ema_f[j - 1] < ema_s[j - 1] and cl[j - 1] < ema_f[j - 1] and roc[j - 1] < 0

            # Exit on EMA cross against open direction
            if ema_f[j] < ema_s[j] and ema_f[j - 1] >= ema_s[j - 1]:
                out.exit_signal[j] = 1
            elif ema_f[j] > ema_s[j] and ema_f[j - 1] <= ema_s[j - 1]:
                out.exit_signal[j] = -1

            sz_mult = float(np.clip(tgt_vol / rv_j, 0.35, 1.50))

            if bull_now and not bull_prev:
                out.direction[j] = 1
                out.risk_dist[j] = sl_mult * atr_j
                out.trail_atr_mult[j] = tr_mult
                out.max_hold_bars[j] = max_hold
                out.size_mult[j] = round(sz_mult, 3)
                out.conf[j] = 72.0
                out.grade[j] = 2
            elif bear_now and not bear_prev:
                out.direction[j] = -1
                out.risk_dist[j] = sl_mult * atr_j
                out.trail_atr_mult[j] = tr_mult
                out.max_hold_bars[j] = max_hold
                out.size_mult[j] = round(sz_mult, 3)
                out.conf[j] = 72.0
                out.grade[j] = 2

        return out
