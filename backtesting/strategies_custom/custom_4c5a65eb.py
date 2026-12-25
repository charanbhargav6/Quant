"""
Volatility Squeeze Breakout v2 (1H Trend-Aligned)
===================================================
Improvements over VolBreakoutSqueezeStrategy:
  1. Operates on 1h bars instead of noisy 15m (reduces spread/cost drag by ~3-4x).
  2. Adds causal EMA trend alignment + Kaufman Efficiency Ratio filter so squeeze breakouts
     only fire when directional trend energy exists (avoids false range whipsaws).
  3. Combines initial ATR stop with wider ATR trailing stop + optional R:R TP cap.
"""
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


def _wilder_atr(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, period: int = 14) -> np.ndarray:
    prev_c = np.r_[cl[0], cl[:-1]]
    tr = np.maximum.reduce([hi - lo, np.abs(hi - prev_c), np.abs(lo - prev_c)])
    return pd.Series(tr).ewm(alpha=1.0 / max(1, period), adjust=False).mean().to_numpy(dtype=float)


class VolBreakoutSqueezeV2Strategy(Strategy):
    key = "vol_squeeze_v2"
    label = "Volatility Squeeze Breakout v2 (1H Trend-Aligned)"
    TIMEFRAME = "1h"
    MARKET = "gold"
    INSTRUMENTS = ("XAUUSD=X",)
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
        "min_rr": 1.5,
        "max_open": 1,
    }
    PARAMS = (
        ParamSpec("bb_len", 20, 14, 30, 4, "int"),
        ParamSpec("kc_mult", 2.0, 1.25, 2.50, 0.25, "float"),
        ParamSpec("squeeze_bars", 3, 1, 6, 1, "int"),
        ParamSpec("ema_slow", 70, 30, 90, 10, "int"),
        ParamSpec("er_min", 0.15, 0.05, 0.30, 0.05, "float"),
        ParamSpec("sl_atr_mult", 2.25, 1.25, 3.0, 0.25, "float"),
        ParamSpec("trail_atr_mult", 2.5, 1.5, 4.0, 0.25, "float"),
        ParamSpec("max_hold_bars", 36, 24, 96, 12, "int"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        out.trail_atr_mult = np.full(n, np.nan, dtype=float)
        out.max_hold_bars = np.full(n, np.nan, dtype=float)

        bb_len = int(self.params.get("bb_len", 20))
        kc_mult = float(self.params.get("kc_mult", 2.0))
        sq_bars = int(self.params.get("squeeze_bars", 3))
        ema_slow_n = int(self.params.get("ema_slow", 70))
        er_min = float(self.params.get("er_min", 0.15))
        sl_mult = float(self.params.get("sl_atr_mult", 2.25))
        tr_mult = float(self.params.get("trail_atr_mult", 2.5))
        max_hold = float(self.params.get("max_hold_bars", 36))

        start = max(bb_len + sq_bars + 5, ema_slow_n + 5)
        if n <= start or "time" not in df.columns:
            return out

        hi = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
        lo = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
        cl = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
        cl_s = pd.Series(cl)

        atr = _wilder_atr(hi, lo, cl, 14)
        mid = cl_s.rolling(bb_len, min_periods=bb_len).mean().to_numpy(dtype=float)
        sd = cl_s.rolling(bb_len, min_periods=bb_len).std(ddof=0).to_numpy(dtype=float)

        bb_hi = mid + 2.0 * sd
        bb_lo = mid - 2.0 * sd
        kc_hi = mid + kc_mult * atr
        kc_lo = mid - kc_mult * atr

        in_sq = (bb_hi < kc_hi) & (bb_lo > kc_lo)
        sq_count = pd.Series(in_sq.astype(float)).rolling(sq_bars, min_periods=sq_bars).sum().shift(1).to_numpy(dtype=float)

        don_hi = pd.Series(hi).rolling(bb_len, min_periods=bb_len).max().shift(1).to_numpy(dtype=float)
        don_lo = pd.Series(lo).rolling(bb_len, min_periods=bb_len).min().shift(1).to_numpy(dtype=float)

        ema_f = cl_s.ewm(span=max(8, ema_slow_n // 2), adjust=False).mean().to_numpy(dtype=float)
        ema_s = cl_s.ewm(span=ema_slow_n, adjust=False).mean().to_numpy(dtype=float)

        # Kaufman Efficiency Ratio over 14 bars (trend vs noise)
        net_chg = (cl_s - cl_s.shift(14)).abs()
        sum_chg = cl_s.diff().abs().rolling(14, min_periods=14).sum()
        er = (net_chg / sum_chg.replace(0.0, np.nan)).fillna(0.0).to_numpy(dtype=float)

        for j in range(start, n):
            atr_j = atr[j]
            if not (np.isfinite(atr_j) and atr_j > 0):
                continue
            if not (np.isfinite(sq_count[j]) and sq_count[j] >= sq_bars):
                continue
            if er[j] < er_min:
                continue

            if np.isfinite(don_hi[j]) and cl[j] > don_hi[j] and cl[j] > ema_f[j] and ema_f[j] > ema_s[j]:
                out.direction[j] = 1
                out.risk_dist[j] = sl_mult * atr_j
                out.trail_atr_mult[j] = tr_mult
                out.max_hold_bars[j] = max_hold
                out.conf[j] = 80.0
                out.grade[j] = 2
            elif np.isfinite(don_lo[j]) and cl[j] < don_lo[j] and cl[j] < ema_f[j] and ema_f[j] < ema_s[j]:
                out.direction[j] = -1
                out.risk_dist[j] = sl_mult * atr_j
                out.trail_atr_mult[j] = tr_mult
                out.max_hold_bars[j] = max_hold
                out.conf[j] = 80.0
                out.grade[j] = 2

        return out