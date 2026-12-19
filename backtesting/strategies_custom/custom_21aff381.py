import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


class EHLRv3Strategy(Strategy):
    TIMEFRAME = "5m"
    MARKET = "forex"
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
        ParamSpec("confirm_bars", 3.0, 1.0, 10.0, 1.0, "int"),
        ParamSpec("cluster_tol_atr", 0.35, 0.1, 1.0, 0.05, "float"),
        ParamSpec("sweep_atr_min", 0.14, 0.01, 0.5, 0.01, "float"),
        ParamSpec("body_mult", 1.35, 0.5, 3.0, 0.1, "float"),
        ParamSpec("sl_atr_buf", 0.30, 0.05, 1.0, 0.05, "float"),
        ParamSpec("rr_target", 2.6, 1.0, 5.0, 0.1, "float"),
        ParamSpec("min_level_age", 8.0, 0.0, 30.0, 1.0, "int"),
        ParamSpec("max_hold_bars", 48.0, 10.0, 200.0, 1.0, "int"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        if n < 50:
            return out

        confirm_bars = int(self.params.get("confirm_bars", 3.0))
        cluster_tol_atr = float(self.params.get("cluster_tol_atr", 0.35))
        sweep_atr_min = float(self.params.get("sweep_atr_min", 0.14))
        body_mult = float(self.params.get("body_mult", 1.35))
        sl_atr_buf = float(self.params.get("sl_atr_buf", 0.30))
        rr_target = float(self.params.get("rr_target", 2.6))
        min_level_age = int(self.params.get("min_level_age", 8.0))
        max_hold_bars = int(self.params.get("max_hold_bars", 48.0))

        t_idx = pd.DatetimeIndex(pd.to_datetime(df["time"], utc=True)).as_unit("ns")
        m5 = pd.DataFrame(
            {
                "open": df["open"].to_numpy(),
                "high": df["high"].to_numpy(),
                "low": df["low"].to_numpy(),
                "close": df["close"].to_numpy(),
            },
            index=t_idx,
        )

        o = m5["open"]
        h = m5["high"]
        l = m5["low"]
        c = m5["close"]

        pc = c.shift(1)
        tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
        atr_s = tr.ewm(alpha=1 / 14, adjust=False).mean()
        a = atr_s.to_numpy()

        d15 = m5.resample("15min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        if len(d15) < confirm_bars * 2 + 5:
            return out

        k = confirm_bars
        w = 2 * k + 1
        ext_h = d15["high"].rolling(w, min_periods=w).max()
        ext_l = d15["low"].rolling(w, min_periods=w).min()
        centre_h = d15["high"].shift(k)
        centre_l = d15["low"].shift(k)

        sh_bool = ((centre_h == ext_h) & centre_h.notna()).fillna(False)
        sl_bool = ((centre_l == ext_l) & centre_l.notna()).fillna(False)

        swing_hi = centre_h.where(sh_bool).values
        swing_lo = centre_l.where(sl_bool).values

        a15_series = atr_s.reindex(d15.index + pd.Timedelta(minutes=10), method="ffill")
        a15 = a15_series.to_numpy()

        n15 = len(d15)
        eqh = np.full(n15, np.nan)
        eql = np.full(n15, np.nan)

        for i in range(5, n15):
            if sh_bool.iat[i]:
                rec = swing_hi[max(0, i - 20) : i]
                rec = rec[~np.isnan(rec)]
                if len(rec) and (np.abs(rec - swing_hi[i]) / (a15[i] + 1e-12) < cluster_tol_atr).any():
                    eqh[i] = swing_hi[i]
            if sl_bool.iat[i]:
                rec = swing_lo[max(0, i - 20) : i]
                rec = rec[~np.isnan(rec)]
                if len(rec) and (np.abs(rec - swing_lo[i]) / (a15[i] + 1e-12) < cluster_tol_atr).any():
                    eql[i] = swing_lo[i]

        eqh_s = pd.Series(eqh, index=d15.index)
        eql_s = pd.Series(eql, index=d15.index)
        pos_s = pd.Series(np.arange(n15), index=d15.index)

        age_h = pos_s - pos_s.where(eqh_s.notna()).ffill()
        age_l = pos_s - pos_s.where(eql_s.notna()).ffill()

        EH_15 = eqh_s.ffill().shift(1)
        EL_15 = eql_s.ffill().shift(1)
        AH_15 = age_h.shift(1)
        AL_15 = age_l.shift(1)

        t_index_val = t_idx.asi8

        def map_htf(ser: pd.Series) -> np.ndarray:
            htf_df = pd.DataFrame({"val": ser.values}, index=pd.DatetimeIndex(ser.index).as_unit("ns"))
            htf_df = htf_df.dropna()
            if htf_df.empty:
                return np.full(len(t_idx), np.nan)
            htf_df["avail_ns"] = htf_df.index.asi8 + pd.Timedelta(minutes=15).value
            htf_df = htf_df.sort_values("avail_ns")
            merged = pd.merge_asof(
                pd.DataFrame({"avail_ns": t_index_val}, index=t_idx),
                htf_df,
                on="avail_ns",
                direction="backward",
            )
            return merged["val"].to_numpy()

        EH = map_htf(EH_15)
        EL = map_htf(EL_15)
        AH = map_htf(AH_15)
        AL = map_htf(AL_15)

        body_s = c - o
        avg_body = body_s.abs().rolling(20, min_periods=1).mean()
        bull_disp = (body_s > 0) & (body_s >= body_mult * avg_body)
        bear_disp = (-body_s > 0) & (-body_s >= body_mult * avg_body)

        hour = t_idx.hour
        kz = ((hour >= 7) & (hour < 10)) | ((hour >= 12) & (hour < 15))

        el_arr = EL
        eh_arr = EH
        al_arr = AL
        ah_arr = AH

        el_valid = ~np.isnan(el_arr)
        eh_valid = ~np.isnan(eh_arr)

        sweep_cond_l = (el_arr - l.to_numpy()) / (a + 1e-12) >= sweep_atr_min
        close_cond_l = c.to_numpy() > el_arr
        bull = sweep_cond_l & close_cond_l & bull_disp.to_numpy() & kz & el_valid

        sweep_cond_s = (h.to_numpy() - eh_arr) / (a + 1e-12) >= sweep_atr_min
        close_cond_s = c.to_numpy() < eh_arr
        bear = sweep_cond_s & close_cond_s & bear_disp.to_numpy() & kz & eh_valid

        if min_level_age > 0:
            bull &= al_arr >= min_level_age
            bear &= ah_arr >= min_level_age

        c4 = c.resample("4h").last().dropna()
        c4_shift = c4.shift(1)
        bias_15 = np.sign(c4 - c4_shift).shift(1)
        bias_arr = map_htf(bias_15)
        bias_arr = np.nan_to_num(bias_arr, nan=0.0)

        bull &= bias_arr >= 0
        bear &= bias_arr <= 0

        long_stop = l.to_numpy() - sl_atr_buf * a
        short_stop = h.to_numpy() + sl_atr_buf * a
        long_risk = c.to_numpy() - long_stop
        short_risk = short_stop - c.to_numpy()

        vl = bull & (long_risk > 0)
        vs = bear & (short_risk > 0)

        out.direction = np.zeros(n, dtype=int)
        out.direction[vl] = 1
        out.direction[vs] = -1

        out.conf = np.full(n, 75.0, dtype=float)
        out.grade = np.ones(n, dtype=int)

        risk_dist_arr = np.full(n, 1.0, dtype=float)
        risk_dist_arr[vl] = long_risk[vl]
        risk_dist_arr[vs] = short_risk[vs]
        out.risk_dist = risk_dist_arr

        tp_dist_arr = np.full(n, 0.0, dtype=float)
        tp_dist_arr[vl] = long_risk[vl] * rr_target
        tp_dist_arr[vs] = short_risk[vs] * rr_target
        out.tp_dist = tp_dist_arr

        out.max_hold_bars = np.full(n, max_hold_bars, dtype=int)

        exit_stop_px_arr = np.full(n, np.nan, dtype=float)
        exit_stop_px_arr[vl] = long_stop[vl]
        exit_stop_px_arr[vs] = short_stop[vs]
        out.exit_stop_px = exit_stop_px_arr

        return out