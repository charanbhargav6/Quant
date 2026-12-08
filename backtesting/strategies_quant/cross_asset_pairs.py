"""
Cross-Asset Pairs / Spread Z-Score Mean Reversion Strategy
==========================================================
Uses causally aligned auxiliary benchmark bars (`AUX_SYMBOLS`) via
`generate_with_context()` to trade spread divergence between correlated
instruments (e.g., XAUUSD vs XAGUSD, EURUSD vs GBPUSD, BTC vs ETH).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


def _wilder_atr(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, period: int = 14) -> np.ndarray:
    prev_c = np.r_[cl[0], cl[:-1]]
    tr = np.maximum.reduce([hi - lo, np.abs(hi - prev_c), np.abs(lo - prev_c)])
    return pd.Series(tr).ewm(alpha=1.0 / max(1, period), adjust=False).mean().to_numpy(dtype=float)


class CrossAssetPairsStrategy(Strategy):
    key = "cross_asset_pairs"
    label = "Cross-Asset Spread Z-Score Mean Reversion"
    TIMEFRAME = "1h"
    AUX_SYMBOLS = ("XAGUSD=X",)
    GATE_POLICY = "agnostic"
    ALLOW_REVERSAL = False
    PARTIAL_STAGES = []
    EXECUTION_RULES = {
        "use_bias": False,
        "use_mtf": False,
        "use_legacy_gates": False,
        "enforce_kill_zones": False,
        "min_rr": 1.2,
        "max_open": 1,
    }
    PARAMS = (
        ParamSpec("lookback", 48, 24, 96, 12, "int"),
        ParamSpec("entry_z", 2.0, 1.5, 3.0, 0.25, "float"),
        ParamSpec("exit_z", 0.25, 0.0, 0.75, 0.25, "float"),
        ParamSpec("sl_atr_mult", 2.0, 1.25, 3.5, 0.25, "float"),
        ParamSpec("tp_atr_mult", 3.0, 1.5, 5.0, 0.5, "float"),
        ParamSpec("max_hold_bars", 48, 16, 96, 16, "int"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        # Fallback if called without context: returns empty signals safely
        return Signals.empty(len(df))

    def generate_with_context(self, df: pd.DataFrame, data_ctx: dict) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        out.tp_dist = np.full(n, np.nan, dtype=float)
        out.exit_signal = np.zeros(n, dtype=np.int8)
        out.max_hold_bars = np.full(n, np.nan, dtype=float)
        if n < 60 or "time" not in df.columns:
            return out

        aux_map = (data_ctx or {}).get("aux") or {}
        if not aux_map:
            return out

        # Pick first matching auxiliary DataFrame
        bench_df = None
        for sym_k in self.AUX_SYMBOLS:
            if sym_k in aux_map and aux_map[sym_k] is not None and not aux_map[sym_k].empty:
                bench_df = aux_map[sym_k]
                break
        if bench_df is None:
            for v in aux_map.values():
                if v is not None and not v.empty:
                    bench_df = v
                    break
        if bench_df is None or "time" not in bench_df.columns:
            return out

        lb = int(self.params["lookback"])
        entry_z = float(self.params["entry_z"])
        exit_z = float(self.params["exit_z"])
        sl_mult = float(self.params["sl_atr_mult"])
        tp_mult = float(self.params["tp_atr_mult"])
        max_hold = float(self.params["max_hold_bars"])

        t_main = pd.DatetimeIndex(pd.to_datetime(df["time"], utc=True)).as_unit("ns")
        t_bench = pd.DatetimeIndex(pd.to_datetime(bench_df["time"], utc=True)).as_unit("ns")
        main_tbl = pd.DataFrame({"ts": t_main.asi8, "cl": pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)})
        bench_tbl = pd.DataFrame({"ts": t_bench.asi8, "bcl": pd.to_numeric(bench_df["close"], errors="coerce").to_numpy(dtype=float)}).sort_values("ts")

        aligned = pd.merge_asof(main_tbl, bench_tbl, on="ts", direction="backward", allow_exact_matches=True)
        cl = aligned["cl"].to_numpy(dtype=float)
        bcl = aligned["bcl"].to_numpy(dtype=float)
        valid = np.isfinite(cl) & (cl > 0) & np.isfinite(bcl) & (bcl > 0)
        if valid.sum() < lb + 10:
            return out

        log_a = pd.Series(np.where(valid, np.log(np.maximum(cl, 1e-12)), np.nan))
        log_b = pd.Series(np.where(valid, np.log(np.maximum(bcl, 1e-12)), np.nan))

        # Causal rolling OLS hedge ratio (lagged 1 bar so spread[j] uses beta[j-1])
        cov = log_a.rolling(lb, min_periods=lb).cov(log_b)
        var_b = log_b.rolling(lb, min_periods=lb).var()
        beta = (cov / var_b.replace(0.0, np.nan)).clip(0.2, 5.0).shift(1)

        spread = log_a - beta * log_b
        mu = spread.rolling(lb, min_periods=lb).mean()
        sd = spread.rolling(lb, min_periods=lb).std(ddof=0)
        z = ((spread - mu) / sd.replace(0.0, np.nan)).to_numpy(dtype=float)

        hi = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
        lo = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
        atr = _wilder_atr(hi, lo, cl, 14)

        for j in range(lb + 2, n):
            zj = z[j]
            z_prev = z[j - 1]
            atr_j = atr[j]
            if not (np.isfinite(zj) and np.isfinite(z_prev) and np.isfinite(atr_j) and atr_j > 0):
                continue

            # Mean-reversion exit signal when spread normalizes back inside +-exit_z
            if z_prev < -exit_z <= zj:
                out.exit_signal[j] = 1
            elif z_prev > exit_z >= zj:
                out.exit_signal[j] = -1

            # Entry when spread crosses beyond +-entry_z
            if zj <= -entry_z and z_prev > -entry_z:
                out.direction[j] = 1
                out.risk_dist[j] = sl_mult * atr_j
                out.tp_dist[j] = tp_mult * atr_j
                out.max_hold_bars[j] = max_hold
                out.conf[j] = min(95.0, 65.0 + abs(zj) * 10.0)
                out.grade[j] = 3 if abs(zj) >= entry_z + 0.5 else 2
            elif zj >= entry_z and z_prev < entry_z:
                out.direction[j] = -1
                out.risk_dist[j] = sl_mult * atr_j
                out.tp_dist[j] = tp_mult * atr_j
                out.max_hold_bars[j] = max_hold
                out.conf[j] = min(95.0, 65.0 + abs(zj) * 10.0)
                out.grade[j] = 3 if abs(zj) >= entry_z + 0.5 else 2

        return out
