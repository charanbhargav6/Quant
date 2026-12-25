"""
Causal Liquidity Sweep Strategy (P1-P7 Pipeline Compatible)
===========================================================
Adapts multi-level Liquidity Sweep + Displacement confirmation cleanly into
CRAVE's causal Strategy/Signals contract:
  - Levels mapped causally strictly BEFORE the sweep confirmation window:
      * PDH / PDL (previous completed UTC day high/low)
      * ASIA_HIGH / ASIA_LOW (00:00-06:59 UTC session bounds from closed bars)
      * 4H confirmed swing highs/lows (causal fractal right-confirm = lookback bars)
      * M15 clustered equal highs/lows (EQH/EQL with >= 2 touches within tolerance)
  - Entry trigger:
      * Wick penetrates mapped liquidity pool by [min_sweep_atr, max_sweep_atr] * ATR
      * Sweep candle or confirmation candle closes back inside the pool
      * Confirmation candle closes in reversal direction with body >= body_mult * avg_body(20)
  - Self-declared SL/TP/Rules:
      * GATE_POLICY = "agnostic" (does not force unrelated SMC/bias overrides)
      * Uses strategy-specific risk_dist (beyond sweep wick + sl_atr_buf * ATR) & tp_dist
"""
from typing import List, Tuple
import numpy as np
import pandas as pd

from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


def _wilder_atr_np(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    prev_c = np.r_[close[0], close[:-1]]
    tr = np.maximum.reduce([high - low, np.abs(high - prev_c), np.abs(low - prev_c)])
    return pd.Series(tr).ewm(alpha=1.0 / period, adjust=False).mean().to_numpy(dtype=float)


def _cluster_levels(values: List[float], tol: float, min_touches: int = 2) -> List[float]:
    if len(values) < min_touches or tol <= 0:
        return []
    vals = sorted(values)
    clusters: List[List[float]] = []
    for v in vals:
        if clusters and abs(v - clusters[-1][-1]) <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [float(np.mean(c)) for c in clusters if len(c) >= min_touches]


def _causal_swings(hi: np.ndarray, lo: np.ndarray, lb: int = 3) -> Tuple[List[Tuple[int, float]], List[Tuple[int, float]]]:
    """Return (swing_highs, swing_lows) as (confirm_bar_idx, price) strictly causal."""
    sh: List[Tuple[int, float]] = []
    sl: List[Tuple[int, float]] = []
    n = len(hi)
    if n < lb * 2 + 1:
        return sh, sl
    for c in range(lb * 2, n):
        p = c - lb
        win_h = hi[p - lb: p + lb + 1]
        win_l = lo[p - lb: p + lb + 1]
        if hi[p] == np.max(win_h):
            sh.append((c, float(hi[p])))
        if lo[p] == np.min(win_l):
            sl.append((c, float(lo[p])))
    return sh, sl


class LiquiditySweepStrategy(Strategy):
    key = "liquidity_sweep"
    label = "Liquidity Sweep + Displacement"
    TIMEFRAME = "5m"
    GATE_POLICY = "agnostic"
    ALLOW_REVERSAL = False
    PARTIAL_STAGES = []   # Strategy uses explicit risk_dist & tp_dist (no forced global partials)
    EXECUTION_RULES = {
        "use_bias": False,
        "use_mtf": False,
        "use_legacy_gates": False,
        "enforce_kill_zones": True,
        "min_rr": 1.5,
        "max_open": 1,
    }
    PARAMS = (
        ParamSpec("confirm_bars", 3, 2, 5, 1, "int"),
        ParamSpec("min_sweep_atr", 0.15, 0.05, 0.50, 0.05, "float"),
        ParamSpec("max_sweep_atr", 2.00, 0.80, 4.00, 0.25, "float"),
        ParamSpec("body_mult", 1.20, 0.90, 2.00, 0.15, "float"),
        ParamSpec("sl_atr_buf", 0.25, 0.10, 0.75, 0.10, "float"),
        ParamSpec("rr_target", 2.00, 1.50, 3.50, 0.25, "float"),
        ParamSpec("eq_tol_atr", 0.20, 0.10, 0.50, 0.05, "float"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        out.tp_dist = np.full(n, np.nan, dtype=float)

        confirm_bars = int(self.params["confirm_bars"])
        min_sw_atr = float(self.params["min_sweep_atr"])
        max_sw_atr = float(self.params["max_sweep_atr"])
        body_mult = float(self.params["body_mult"])
        sl_buf_atr = float(self.params["sl_atr_buf"])
        rr_target = float(self.params["rr_target"])
        eq_tol_atr = float(self.params["eq_tol_atr"])
        start_bar = max(60, confirm_bars + 5)

        if n <= start_bar or "time" not in df.columns:
            return out

        times = pd.to_datetime(df["time"], utc=True)
        op = df["open"].to_numpy(dtype=float)
        hi = df["high"].to_numpy(dtype=float)
        lo = df["low"].to_numpy(dtype=float)
        cl = df["close"].to_numpy(dtype=float)
        atr = _wilder_atr_np(hi, lo, cl, 14)

        bodies = np.abs(cl - op)
        avg_body = pd.Series(bodies).rolling(20, min_periods=5).mean().to_numpy(dtype=float)

        # Precompute causal daily boundaries, Asia session bounds, M15 & H4 swings on prefix-invariant arrays
        dates = times.dt.floor("D")
        hours = times.dt.hour.to_numpy(dtype=int)

        # Incremental causal daily H/L (PDH/PDL becomes visible only once day rolls over)
        pdh = np.full(n, np.nan, dtype=float)
        pdl = np.full(n, np.nan, dtype=float)
        asia_h = np.full(n, np.nan, dtype=float)
        asia_l = np.full(n, np.nan, dtype=float)

        cur_day = dates.iloc[0]
        cur_day_hi, cur_day_lo = hi[0], lo[0]
        prev_day_hi, prev_day_lo = np.nan, np.nan
        cur_asia_hi, cur_asia_lo = np.nan, np.nan
        last_asia_hi, last_asia_lo = np.nan, np.nan

        for i in range(n):
            d_i = dates.iloc[i]
            h_i = hours[i]
            if d_i != cur_day:
                prev_day_hi, prev_day_lo = cur_day_hi, cur_day_lo
                cur_day = d_i
                cur_day_hi, cur_day_lo = hi[i], lo[i]
                cur_asia_hi, cur_asia_lo = np.nan, np.nan
            else:
                cur_day_hi = max(cur_day_hi, hi[i])
                cur_day_lo = min(cur_day_lo, lo[i])

            if 0 <= h_i < 7:
                cur_asia_hi = hi[i] if np.isnan(cur_asia_hi) else max(cur_asia_hi, hi[i])
                cur_asia_lo = lo[i] if np.isnan(cur_asia_lo) else min(cur_asia_lo, lo[i])
            elif not np.isnan(cur_asia_hi):
                # Asia closed at 07:00 UTC — strictly causal from hour >= 7
                last_asia_hi, last_asia_lo = cur_asia_hi, cur_asia_lo

            pdh[i], pdl[i] = prev_day_hi, prev_day_lo
            # Expose Asia range only once 07:00 UTC completed on or after bar i
            if h_i >= 7 and not np.isnan(cur_asia_hi):
                asia_h[i], asia_l[i] = cur_asia_hi, cur_asia_lo
            else:
                asia_h[i], asia_l[i] = last_asia_hi, last_asia_lo

        # Precompute M15 and H4 causal swings (completed buckets only)
        work = pd.DataFrame({"time": times, "open": op, "high": hi, "low": lo, "close": cl}).set_index("time")
        m15 = work.resample("15min").agg({"high": "max", "low": "min"}).dropna()
        h4 = work.resample("4h").agg({"high": "max", "low": "min"}).dropna()

        m15_times_ns = (pd.DatetimeIndex(m15.index).as_unit("ns").asi8 + int(pd.Timedelta("15min").value))
        h4_times_ns = (pd.DatetimeIndex(h4.index).as_unit("ns").asi8 + int(pd.Timedelta("4h").value))
        m15_sh, m15_sl = _causal_swings(m15["high"].to_numpy(), m15["low"].to_numpy(), lb=2)
        h4_sh, h4_sl = _causal_swings(h4["high"].to_numpy(), h4["low"].to_numpy(), lb=3)
        bar_ns = pd.DatetimeIndex(times).as_unit("ns").asi8

        for j in range(start_bar, n):
            atr_j = atr[j]
            avg_b = avg_body[j]
            if not (np.isfinite(atr_j) and atr_j > 0 and np.isfinite(avg_b) and avg_b > 0):
                continue

            # Reference cutoff BEFORE the sweep window [j - confirm_bars .. j] so sweep never redefines its level
            ref_idx = j - confirm_bars - 1
            ref_ns = bar_ns[ref_idx]

            hi_pools: List[float] = []
            lo_pools: List[float] = []

            if np.isfinite(pdh[ref_idx]):
                hi_pools.append(pdh[ref_idx])
            if np.isfinite(pdl[ref_idx]):
                lo_pools.append(pdl[ref_idx])
            if np.isfinite(asia_h[ref_idx]):
                hi_pools.append(asia_h[ref_idx])
            if np.isfinite(asia_l[ref_idx]):
                lo_pools.append(asia_l[ref_idx])

            # Causal H4 swings confirmed before ref_ns (last 6)
            h4_hi_vis = [px for c_k, px in h4_sh if h4_times_ns[c_k] <= ref_ns][-6:]
            h4_lo_vis = [px for c_k, px in h4_sl if h4_times_ns[c_k] <= ref_ns][-6:]
            hi_pools.extend(h4_hi_vis)
            lo_pools.extend(h4_lo_vis)

            # Causal M15 EQH / EQL clustered within eq_tol_atr * atr
            m15_hi_vis = [px for c_k, px in m15_sh if m15_times_ns[c_k] <= ref_ns][-24:]
            m15_lo_vis = [px for c_k, px in m15_sl if m15_times_ns[c_k] <= ref_ns][-24:]
            tol = eq_tol_atr * atr_j
            hi_pools.extend(_cluster_levels(m15_hi_vis, tol=tol))
            lo_pools.extend(_cluster_levels(m15_lo_vis, tol=tol))

            if not hi_pools and not lo_pools:
                continue

            cur_body = bodies[j]
            bull_disp = cl[j] > op[j] and cur_body >= body_mult * avg_b
            bear_disp = cl[j] < op[j] and cur_body >= body_mult * avg_b

            # Check bullish stop-hunt reversal below low liquidity pools
            if bull_disp and lo_pools:
                best_setup = None
                for lvl in lo_pools:
                    win_lo = float(np.min(lo[j - confirm_bars: j + 1]))
                    depth = lvl - win_lo
                    if min_sw_atr * atr_j <= depth <= max_sw_atr * atr_j and cl[j] > lvl:
                        sl_px = win_lo - sl_buf_atr * atr_j
                        risk_d = cl[j] - sl_px
                        if risk_d > 0:
                            # Target next opposing high liquidity pool if >= rr_target, else rr_target * risk_d
                            opposing = [p - cl[j] for p in hi_pools if (p - cl[j]) >= rr_target * risk_d]
                            tp_d = min(opposing) if opposing else (rr_target * risk_d)
                            best_setup = (risk_d, tp_d)
                            break
                if best_setup is not None:
                    out.direction[j] = 1
                    out.risk_dist[j] = best_setup[0]
                    out.tp_dist[j] = best_setup[1]
                    out.conf[j] = 75.0
                    out.grade[j] = 3
                    continue

            # Check bearish stop-hunt reversal above high liquidity pools
            if bear_disp and hi_pools:
                best_setup = None
                for lvl in hi_pools:
                    win_hi = float(np.max(hi[j - confirm_bars: j + 1]))
                    depth = win_hi - lvl
                    if min_sw_atr * atr_j <= depth <= max_sw_atr * atr_j and cl[j] < lvl:
                        sl_px = win_hi + sl_buf_atr * atr_j
                        risk_d = sl_px - cl[j]
                        if risk_d > 0:
                            opposing = [cl[j] - p for p in lo_pools if (cl[j] - p) >= rr_target * risk_d]
                            tp_d = min(opposing) if opposing else (rr_target * risk_d)
                            best_setup = (risk_d, tp_d)
                            break
                if best_setup is not None:
                    out.direction[j] = -1
                    out.risk_dist[j] = best_setup[0]
                    out.tp_dist[j] = best_setup[1]
                    out.conf[j] = 75.0
                    out.grade[j] = 3

        return out
