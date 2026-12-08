"""
Trap v2 — HTF Liquidity-Sweep Reversal (CRAVE Quant Strategy Module)
====================================================================
Converted from trap_all_in_one.py for CRAVE Backtesting Pipeline & Live TradingLoop.

Fixes vs standalone script:
  1. Passes CRAVE AST security gate (numpy/pandas/backtesting imports only).
  2. Fixes HTF weekend look-ahead leakage: zone availability uses the actual close
     time of confirming bar (htf_idx[i + L] + step) rather than calendar arithmetic.
  3. Normalizes datetime resolution to UTC nanoseconds (`as_unit("ns")`) for Pandas 2/3/4 compatibility.
  4. Supports BOTH zone interpretations via `fix_zone_order` ParamSpec:
       - fix_zone_order=1 (default): true liquidity-sweep reversal
         (LONG when HTF swing low is swept & closed back above;
          SHORT when HTF swing high is swept & closed back below).
       - fix_zone_order=0: preserves the swapped tuple unpack from trap_all_in_one.py.
  5. Emits causal `risk_dist`, `tp_dist` (rr * risk_dist), and `max_hold_bars` with
     full Backtest <-> Live TradingLoop parity (`live_parity = True`).
"""
from typing import Tuple
import numpy as np
import pandas as pd

from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


class TrapV2Strategy(Strategy):
    key = "trap_v2_sweep"
    label = "Trap v2 — HTF Liquidity-Sweep Reversal"

    # Auto-extracted by CRAVE Strategy Uploader (/api/strategies/upload_code)
    TIMEFRAME = "5m"
    MARKET = "gold"
    INSTRUMENTS = ["XAUUSD=X"]
    RISK_PER_TRADE = 1.0
    MAX_POSITIONS = 3
    GATE_POLICY = "agnostic"
    EXECUTION_RULES = {
        "max_open": 3,
        "rr": 3.0,
        "min_rr": 3.0,
        "use_bias": False,
        "use_mtf": False,
        "use_legacy_gates": False,
        "enforce_kill_zones": False,
    }
    PARTIAL_STAGES = []
    ALLOW_REVERSAL = False
    EOD_FLATTEN = False

    PARAMS = (
        ParamSpec("buf_atr", 1.5, 0.5, 3.0, 0.25),
        ParamSpec("rr", 3.0, 1.5, 5.0, 0.5),
        ParamSpec("hold_bars", 96, 24, 192, 12, "int"),
        ParamSpec("min_risk_atr", 0.3, 0.1, 1.0, 0.1),
        ParamSpec("no_fri_after_hr", 15, 10, 21, 1, "int"),
        ParamSpec("use_books_8", 1, 0, 1, 1, "int"),
        ParamSpec("fix_zone_order", 1, 0, 1, 1, "int"),
    )
    WARMUP = 288

    BOOKS_3: Tuple[Tuple[str, int, int], ...] = (
        ("4h", 6, 3),
        ("2h", 6, 2),
        ("1h", 8, 2),
    )
    BOOKS_8: Tuple[Tuple[str, int, int], ...] = (
        ("4h", 6, 3),
        ("4h", 8, 3),
        ("4h", 4, 2),
        ("2h", 6, 2),
        ("2h", 8, 2),
        ("2h", 4, 2),
        ("1h", 8, 2),
        ("1h", 12, 2),
    )

    def _causal_htf_zones(
        self,
        m5: pd.DataFrame,
        m5_close_ns: np.ndarray,
        rule: str,
        lookback: int,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Return (buy_zone_swing_low, sell_zone_swing_high) aligned causally to M5 bar closes."""
        n = len(m5)
        htf = (
            m5.resample(rule)
            .agg({"open": "first", "high": "max", "low": "min", "close": "last"})
            .dropna(subset=["open", "high", "low", "close"])
        )
        nh = len(htf)
        if nh < 2 * lookback + 1:
            empty = np.full(n, np.nan, dtype="float64")
            return empty, empty.copy()

        hv = htf["high"].to_numpy(dtype="float64")
        lv = htf["low"].to_numpy(dtype="float64")
        step_ns = int(pd.Timedelta(rule).as_unit("ns").value)
        ht_ns = htf.index.as_unit("ns").asi8

        sz_rows = []
        bz_rows = []
        for i in range(lookback, nh - lookback):
            # Confirming bar i + lookback only finishes when its candle closes (+ step_ns).
            avail = int(ht_ns[i + lookback]) + step_ns
            if np.all(hv[i] >= hv[i - lookback:i]) and np.all(hv[i] > hv[i + 1:i + lookback + 1]):
                sz_rows.append((avail, float(hv[i])))
            if np.all(lv[i] <= lv[i - lookback:i]) and np.all(lv[i] < lv[i + 1:i + lookback + 1]):
                bz_rows.append((avail, float(lv[i])))

        base = pd.DataFrame({"key": m5_close_ns})
        out = []
        for rows, col in ((bz_rows, "bz"), (sz_rows, "sz")):
            if not rows:
                out.append(np.full(n, np.nan, dtype="float64"))
                continue
            zdf = pd.DataFrame(rows, columns=["avail", col]).sort_values("avail")
            merged = pd.merge_asof(
                base,
                zdf,
                left_on="key",
                right_on="avail",
                direction="backward",
                allow_exact_matches=True,
            )
            out.append(merged[col].to_numpy(dtype="float64"))
        return out[0], out[1]

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        if n < self.WARMUP:
            return out

        p = self.params
        buf_atr = float(p["buf_atr"])
        rr = float(p["rr"])
        hold_bars = int(p["hold_bars"])
        min_risk_atr = float(p["min_risk_atr"])
        no_fri_hr = int(p["no_fri_after_hr"])
        books = self.BOOKS_8 if int(p["use_books_8"]) >= 1 else self.BOOKS_3
        fix_order = int(p["fix_zone_order"]) >= 1

        raw_t = df["time"] if "time" in df.columns else df.index
        t_idx = pd.DatetimeIndex(pd.to_datetime(raw_t, utc=True)).as_unit("ns")
        o = pd.to_numeric(df["open"], errors="coerce").to_numpy(dtype="float64")
        h = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype="float64")
        l = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype="float64")
        c = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype="float64")

        m5 = pd.DataFrame({"open": o, "high": h, "low": l, "close": c}, index=t_idx)
        m5_close_ns = t_idx.asi8 + int(pd.Timedelta("5min").as_unit("ns").value)

        pc = np.roll(c, 1)
        pc[0] = c[0]
        tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
        atr = pd.Series(tr).rolling(14, min_periods=1).mean().to_numpy(dtype="float64")

        if "spread" in df.columns:
            sp_raw = pd.to_numeric(df["spread"], errors="coerce").fillna(0.0).to_numpy(dtype="float64")
            sp = np.where(sp_raw > np.maximum(atr * 2.0, 1e-9), sp_raw * 0.01, sp_raw)
        else:
            sp = np.zeros(n, dtype="float64")

        dow = t_idx.day_of_week.to_numpy()
        hour = t_idx.hour.to_numpy()
        sess_ok = (dow < 5) & ~((dow == 4) & (hour >= no_fri_hr)) & (np.arange(n) >= self.WARMUP)

        direction = np.zeros(n, dtype=np.int8)
        risk_dist = np.full(n, np.nan, dtype="float64")
        tp_dist = np.full(n, np.nan, dtype="float64")
        conf = np.zeros(n, dtype="float64")
        grade = np.zeros(n, dtype="int8")
        max_hold = np.full(n, np.nan, dtype="float64")

        for rule, lookback, book_grade in books:
            buy_z, sell_z = self._causal_htf_zones(m5, m5_close_ns, rule, lookback)
            long_zone, short_zone = (buy_z, sell_z) if fix_order else (sell_z, buy_z)

            for side, z_arr, sweep_ok, extreme in (
                (1, long_zone, (l < long_zone) & (c > long_zone), l),
                (-1, short_zone, (h > short_zone) & (c < short_zone), h),
            ):
                mask = sess_ok & np.isfinite(z_arr) & sweep_ok & np.isfinite(atr) & (atr > 0)
                ix = np.where(mask)[0]
                if len(ix) == 0:
                    continue
                # Fire only on first M5 sweep per zone level
                keep = np.r_[True, z_arr[ix][1:] != z_arr[ix][:-1]]
                ix = ix[keep]

                # Fill only bars not already claimed by a higher-priority HTF book
                free = direction[ix] == 0
                ix = ix[free]
                if len(ix) == 0:
                    continue

                rd = np.maximum(np.abs(c[ix] - extreme[ix]) + buf_atr * atr[ix] + sp[ix], min_risk_atr * atr[ix])
                direction[ix] = side
                risk_dist[ix] = rd
                tp_dist[ix] = rd * rr
                max_hold[ix] = float(hold_bars)
                grade[ix] = book_grade
                conf[ix] = 85.0 if book_grade >= 3 else 78.0

        out.direction = direction
        out.risk_dist = risk_dist
        out.tp_dist = tp_dist
        out.max_hold_bars = max_hold
        out.grade = grade
        out.conf = conf
        return out