"""
Gold-EURUSD Cross-Asset Spread & Divergence (Fixed CrossAssetPairs)
====================================================================
Fixes CrossAssetPairsStrategy:
  1. Uses AUX_SYMBOLS = ("EURUSD=X",) which has full cached data & live parity.
  2. Computes causal rolling OLS beta & Z-score of log(XAUUSD) vs log(EURUSD) with
     lagged beta (.shift(1)) and strictly backward merge_asof.
  3. Adds trend/z-score reversion confirmation (Z turns back toward mean) rather than
     catching a falling knife mid-breakout.
"""
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


def _wilder_atr(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, period: int = 14) -> np.ndarray:
    prev_c = np.r_[cl[0], cl[:-1]]
    tr = np.maximum.reduce([hi - lo, np.abs(hi - prev_c), np.abs(lo - prev_c)])
    return pd.Series(tr).ewm(alpha=1.0 / max(1, period), adjust=False).mean().to_numpy(dtype=float)


class GoldEurDivergenceStrategy(Strategy):
    key = "gold_eur_divergence"
    label = "Gold-EURUSD Cross-Asset Z-Score Reversion (1H)"
    TIMEFRAME = "1h"
    MARKET = "gold"
    INSTRUMENTS = ("XAUUSD=X",)
    AUX_SYMBOLS = ("EURUSD=X",)
    RISK_PER_TRADE = 1.0
    MAX_POSITIONS = 1
    GATE_POLICY = "agnostic"
    ALLOW_REVERSAL = False
    EOD_FLATTEN = False
    PARTIAL_STAGES = []
    EXECUTION_RULES = {
        "use_bias": False,
        "use_mtf": False,
        "use_legacy_gates": False,
        "enforce_kill_zones": False,
        "min_rr": 1.3,
        "max_open": 1,
    }
    PARAMS = (
        ParamSpec("lookback", 72, 36, 120, 12, "int"),
        ParamSpec("entry_z", 2.0, 1.5, 3.0, 0.25, "float"),
        ParamSpec("exit_z", 0.25, 0.0, 0.75, 0.25, "float"),
        ParamSpec("sl_atr_mult", 2.25, 1.5, 3.5, 0.25, "float"),
        ParamSpec("tp_atr_mult", 3.50, 2.0, 5.0, 0.50, "float"),
        ParamSpec("max_hold_bars", 48, 24, 96, 12, "int"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        return Signals.empty(len(df))

    def generate_with_context(self, df: pd.DataFrame, data_ctx: dict) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        out.tp_dist = np.full(n, np.nan, dtype=float)
        out.exit_signal = np.zeros(n, dtype=np.int8)
        out.max_hold_bars = np.full(n, np.nan, dtype=float)

        lb = int(self.params.get("lookback", 72))
        entry_z = float(self.params.get("entry_z", 2.0))
        exit_z = float(self.params.get("exit_z", 0.25))
        sl_mult = float(self.params.get("sl_atr_mult", 2.25))
        tp_mult = float(self.params.get("tp_atr_mult", 3.50))
        max_hold = float(self.params.get("max_hold_bars", 48))
        start = max(lb + 3, 4)

        if n <= start or "time" not in df.columns:
            return out

        aux_map = (data_ctx or {}).get("aux") or {}
        bench_df = None
        for sym_k in self.AUX_SYMBOLS:
            if sym_k in aux_map and aux_map[sym_k] is not None and not aux_map[sym_k].empty:
                bench_df = aux_map[sym_k]
                break
        if bench_df is None or "time" not in bench_df.columns:
            return out

        t_main = pd.DatetimeIndex(pd.to_datetime(df["time"], utc=True)).as_unit("ns")
        t_bench = pd.DatetimeIndex(pd.to_datetime(bench_df["time"], utc=True)).as_unit("ns")
        main_tbl = pd.DataFrame({"ts": t_main.asi8, "cl": pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)})
        bench_tbl = pd.DataFrame({"ts": t_bench.asi8, "bcl": pd.to_numeric(bench_df["close"], errors="coerce").to_numpy(dtype=float)}).sort_values("ts")

        aligned = pd.merge_asof(main_tbl, bench_tbl, on="ts", direction="backward", allow_exact_matches=True)
        cl = aligned["cl"].to_numpy(dtype=float)
        bcl = aligned["bcl"].to_numpy(dtype=float)
        valid = np.isfinite(cl) & (cl > 0) & np.isfinite(bcl) & (bcl > 0)
        if valid.sum() < start:
            return out

        log_a = pd.Series(np.where(valid, np.log(np.maximum(cl, 1e-12)), np.nan))
        log_b = pd.Series(np.where(valid, np.log(np.maximum(bcl, 1e-12)), np.nan))

        cov = log_a.rolling(lb, min_periods=lb).cov(log_b)
        var_b = log_b.rolling(lb, min_periods=lb).var()
        beta = (cov / var_b.replace(0.0, np.nan)).clip(0.1, 5.0).shift(1)

        spread = log_a - beta * log_b
        mu = spread.rolling(lb, min_periods=lb).mean().shift(1)
        sd = spread.rolling(lb, min_periods=lb).std(ddof=0).shift(1)
        z = ((spread - mu) / sd.replace(0.0, np.nan)).to_numpy(dtype=float)

        hi = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
        lo = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
        atr = _wilder_atr(hi, lo, cl, 14)

        for j in range(start, n):
            zj = z[j]
            zp = z[j - 1]
            atr_j = atr[j]
            if not (np.isfinite(zj) and np.isfinite(zp) and np.isfinite(atr_j) and atr_j > 0):
                continue

            if zp < -exit_z <= zj:
                out.exit_signal[j] = 1
            elif zp > exit_z >= zj:
                out.exit_signal[j] = -1

            # Enter on turn-back confirmation from extreme Z (prevents catching vertical divergence)
            if zp <= -entry_z and zj > zp and zj < 0:
                out.direction[j] = 1
                out.risk_dist[j] = sl_mult * atr_j
                out.tp_dist[j] = tp_mult * atr_j
                out.max_hold_bars[j] = max_hold
                out.conf[j] = min(95.0, 68.0 + abs(zp) * 8.0)
                out.grade[j] = 3 if abs(zp) >= entry_z + 0.5 else 2
            elif zp >= entry_z and zj < zp and zj > 0:
                out.direction[j] = -1
                out.risk_dist[j] = sl_mult * atr_j
                out.tp_dist[j] = tp_mult * atr_j
                out.max_hold_bars[j] = max_hold
                out.conf[j] = min(95.0, 68.0 + abs(zp) * 8.0)
                out.grade[j] = 3 if abs(zp) >= entry_z + 0.5 else 2

        return out