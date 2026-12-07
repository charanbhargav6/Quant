"""
Causal Mean Reversion Strategy (P1-P7 Pipeline Compatible)
==========================================================
Wraps MeanReversionEngine logic in the causal Strategy/Signals contract so it
can be walk-forward & PBO validated properly instead of relying on comments.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


class MeanReversionStrategy(Strategy):
    key = "mean_reversion"
    label = "Bollinger + RSI Mean Reversion"
    TIMEFRAME = "15m"
    GATE_POLICY = "agnostic"
    ALLOW_REVERSAL = False
    PARTIAL_STAGES: list = []
    EXECUTION_RULES = {
        "use_bias": False,
        "use_mtf": False,
        "use_legacy_gates": False,
        "min_rr": 1.5,
        "max_open": 1,
    }
    PARAMS = (
        ParamSpec("bb_period", 20, 14, 30, 2, "int"),
        ParamSpec("bb_std", 2.0, 1.5, 2.8, 0.25, "float"),
        ParamSpec("rsi_oversold", 30, 20, 40, 2, "int"),
        ParamSpec("rsi_overbought", 70, 60, 80, 2, "int"),
        ParamSpec("min_rr", 1.5, 1.0, 2.5, 0.25, "float"),
        ParamSpec("max_hold_bars", 8, 4, 24, 2, "int"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        out.tp_dist = np.full(n, np.nan, dtype=float)
        out.max_hold_bars = np.full(n, float(self.params["max_hold_bars"]), dtype=float)
        if n < 50:
            return out

        bb_p = int(self.params["bb_period"])
        bb_std = float(self.params["bb_std"])
        rsi_os = float(self.params["rsi_oversold"])
        rsi_ob = float(self.params["rsi_overbought"])
        min_rr = float(self.params["min_rr"])

        close = df["close"].astype(float)
        mid = close.rolling(bb_p).mean().to_numpy()
        sd = close.rolling(bb_p).std().to_numpy()
        upper = mid + bb_std * sd
        lower = mid - bb_std * sd

        delta = close.diff()
        gain = delta.clip(lower=0).rolling(14).mean()
        loss = (-delta.clip(upper=0)).rolling(14).mean()
        rsi = (100 - 100 / (1 + gain / loss.replace(0, np.nan))).to_numpy()

        vol = df["volume"].to_numpy(dtype=float) if "volume" in df.columns else np.ones(n)
        vol_avg = pd.Series(vol).rolling(20, min_periods=5).mean().to_numpy()
        cl = close.to_numpy()

        for j in range(bb_p + 15, n):
            if not (np.isfinite(upper[j]) and np.isfinite(lower[j]) and np.isfinite(rsi[j])):
                continue
            width = upper[j] - lower[j]
            if width <= 0:
                continue
            # Volume exhaustion filter (non-spike) when real volume available
            if vol_avg[j] > 0 and vol[j] > vol_avg[j] * 1.5:
                continue

            c_j = cl[j]
            if c_j <= lower[j] * 1.002 and rsi[j] <= rsi_os:
                sl_d = 0.4 * width
                tp_d = max(0.0, mid[j] - c_j)
                if sl_d > 0 and (tp_d / sl_d) >= min_rr:
                    out.direction[j] = 1
                    out.risk_dist[j] = sl_d
                    out.tp_dist[j] = tp_d
                    out.conf[j] = 70.0
                    out.grade[j] = 2
            elif c_j >= upper[j] * 0.998 and rsi[j] >= rsi_ob:
                sl_d = 0.4 * width
                tp_d = max(0.0, c_j - mid[j])
                if sl_d > 0 and (tp_d / sl_d) >= min_rr:
                    out.direction[j] = -1
                    out.risk_dist[j] = sl_d
                    out.tp_dist[j] = tp_d
                    out.conf[j] = 70.0
                    out.grade[j] = 2

        return out
